# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""U2 terminal-current, AC, noise, temperature and analog extractions."""
import math
from .config import EPS0, LENGTHS, TEMPERATURES
from .scoring import gate_annotation, gate_cause, bound_cause
from .spice import MeasurementError, ExtractionError, DependencyError, Deadline

CURRENT_FLOOR_A = 1e-15  # Numerical floor used by the terminal-current checks.

def threshold(v, current, level):
    """Interpolate only an in-window ascending log-current crossing."""
    pairs=[(float(x),float(y)) for x,y in zip(v,current) if y>0]
    if len(pairs)<2 or level<=0:
        raise ExtractionError('constant-current threshold has fewer than two positive samples')
    target=math.log10(level)
    for (x0,i0),(x1,i1) in zip(pairs,pairs[1:]):
        y0,y1=math.log10(i0),math.log10(i1)
        if y0<=target<=y1 and y1>y0:
            return x0+(target-y0)*(x1-x0)/(y1-y0)
    raise ExtractionError('constant-current threshold not bracketed on '
        f'{pairs[0][0]:g}–{pairs[-1][0]:g} V: target={level:.9g} A, '
        f'first={pairs[0][1]:.9g} A, last={pairs[-1][1]:.9g} A; no extrapolation')


def ft_peak(samples):
    """Peak over the entire prescribed window, including signed off-region gm."""
    frequencies=[]
    for vg,gm,cgg in samples:
        if not all(math.isfinite(x) for x in (vg,gm,cgg)) or cgg<=0:
            raise ExtractionError(f'fT unavailable at |Vgs|={vg:g} V: drain gm={gm:.9g} S, Cgg={cgg:.9g} F')
        frequencies.append(gm/(2*math.pi*cgg)*1e-9)
    if not frequencies or max(frequencies)<=0:
        raise ExtractionError('fT has no positive peak in the prescribed 0.2–1 V window; maximum drain gm='
                              +format(max((point[1] for point in samples),default=0),'.9g')+' S')
    return max(frequencies)


def af_extract(frequency, sid):
    import numpy as np
    from scipy.optimize import nnls
    frequency, sid = np.asarray(frequency), np.asarray(sid)
    if np.any(sid <= 0):
        raise ExtractionError('nonpositive noise spectrum')
    scale = float(max(sid))
    best = (math.inf, None)
    for i in range(1001):
        exponent = 0.5 + i*0.001
        design = np.column_stack((frequency**(-exponent), np.ones(len(frequency))))
        coeff, _ = nnls(design, sid/scale)
        predicted = design @ coeff
        if np.any(predicted <= 0):
            continue
        loss = float(np.sum((np.log10(predicted)-np.log10(sid/scale))**2))
        if loss < best[0]:
            best = loss, exponent
    if best[1] is None:
        raise ExtractionError('AF nonnegative fit failed')
    return best[1]


class Measurements:
    def __init__(self, simulator, polarity, parameters, defaults=None):
        self.sim = simulator
        self.p = polarity
        self.prefix = polarity.upper()
        self.parameters = parameters
        self.card_values = {**(defaults or {}), **parameters}
        self.values, self.errors, self.checks, self.reported = {}, {}, {}, {}
        self.error_kinds = {}
        self.execution_errors = []
        self.iv_data, self.iv_errors = {}, {}
        self.off_points = {}
        self.details = {'gate_flags': [], 'gate_flag_count': 0, 'extraction_points': []}
        self.devices = [{'l': length} for length in LENGTHS]
        self.meshes = {}
        self.gates, self.iv_gates = {}, {}

    def safe(self, identifiers, operation):
        try:
            operation()
        except Deadline:
            raise
        except (MeasurementError, ValueError, ArithmeticError, IndexError, KeyError) as exc:
            message = str(exc)[-600:]
            kind=('DEPENDENCY_FAIL' if isinstance(exc,DependencyError) else
                  'EXTRACTION_FAIL' if isinstance(exc,ExtractionError) else 'EXECUTION_ERROR')
            if kind=='EXECUTION_ERROR':self.execution_errors.append(message)
            for identifier in identifiers:
                self.errors[identifier] = message
                self.error_kinds[identifier] = kind

    def cache_threshold(self, group, temp, vd, vg, source, current=None):
        key=(group,temp,vd)
        length=LENGTHS[0 if group=='S' else 1]
        vt=None
        try:
            vt=threshold(vg,source,1e-7*1e-6/length)
        except ExtractionError as exc:
            self.iv_errors[key]=str(exc)
            if temp==27:
                identifier=f'{self.prefix}-{group}-0{1 if vd==0.05 else 2}'
                self.errors[identifier]=str(exc)
                self.error_kinds[identifier]='EXTRACTION_FAIL'
        self.iv_data[key]=(vg,current,vt)
        if vt is not None and temp==27:
            identifier=f'{self.prefix}-{group}-0{1 if vd==0.05 else 2}'
            self.values[identifier]=vt
        return vt

    def required_value(self, identifier):
        if identifier not in self.values:
            raise DependencyError('requires '+identifier+': '+self.errors.get(identifier,'not measured'))
        return self.values[identifier]

    def required_iv(self, group, temp, vd):
        key=(group,temp,vd)
        data=self.iv_data.get(key)
        if data is None or data[2] is None:
            cause=self.iv_errors.get(key,'DC sweep unavailable')
            raise DependencyError(f'requires {group} Vth at T={temp:g} C, |Vds|={vd:g} V: '+cause)
        return data

    def record_gate(self, identifiers, device, vg, vd, currents, temp=27, terminal='source', note=''):
        device={'l':device} if not isinstance(device,dict) else device
        item={'L_m':device['l'],'W_m':device.get('w',1e-6),'Vg_V':abs(float(vg)),
              'Vd_V':abs(float(vd)),'T_C':temp,'Ig_A':abs(float(currents[2])),
              'I_A':abs(float(currents[{'source':0,'drain':1,'gate':2}[terminal]])),
              'terminal':terminal}
        if note:item['note']=note
        for identifier in identifiers:self.gates.setdefault(identifier,[]).append(item)
        return item

    def check(self, identifier, passed, gate_points=None, **details):
        cause=details.pop('cause','')
        if not passed and not cause:
            pairs=[('maximum_ceiling_ratio',0,1),('maximum_per_V',0,1.602176634e-19/(1.380649e-23*300.15)),
                   ('maximum_relative_refinement_error',0,0.01),('maximum_difference_A',0,details.get('ceiling_A',math.inf)),
                   ('excess_nA',-math.inf,details.get('ceiling_nA',math.inf)),
                   ('value_cm_s',0,details.get('ceiling_cm_s',math.inf))]
            for key,lo,hi in pairs:
                if key in details:cause=bound_cause(details[key],lo,hi,key);break
            if identifier.startswith('monotonic'):
                measured=min(details['minimum_dIs_dVg_step_A'],details['minimum_dIs_dVd_step_A'])
                cause=bound_cause(measured,-details['current_floor_A'],math.inf,'minimum current step A')
            if identifier.startswith('temperature-sign'):
                value=details.get('slope_mV_K')
                cause='temperature slope unavailable' if value is None else f'slope={value:.9g} mV/K must be <0; margin={value:.9g}'
        annotation=gate_annotation(gate_points if gate_points is not None else self.gates.get(identifier))
        cause='; '.join(c for c in [cause,gate_cause(annotation)] if c)
        self.checks[identifier]={'verdict':'PASS' if passed else 'FAIL','gate':annotation,'cause':cause,**details}

    def flag(self, context, gate, current):
        import numpy as np
        gate, current = np.asarray(gate), np.asarray(current)
        flags = gate > 0.01*np.maximum(current, 1e-300)
        count = int(np.count_nonzero(flags))
        self.details['gate_flag_count'] += count
        if count:
            self.details['gate_flags'].append({'context':context, 'count':count,
                'maximum_gate_A':float(np.max(gate[flags])),
                'maximum_ratio':float(np.max(gate[flags]/np.maximum(current[flags], 1e-300)))})

    def point(self, length, vg, vd, temp=27):
        import numpy as np
        currents = np.abs(self.sim.point(self.p, self.parameters, [{'l':length}], vg, vd, temp))
        record = {'L_m':length, 'Vgs_magnitude':vg, 'Vds_magnitude':vd,
                  'temperature_C':temp, 'Is_A':float(currents[0]),
                  'Id_A':float(currents[1]), 'Ig_A':float(currents[2])}
        self.details['extraction_points'].append(record)
        self.flag(f'point L={length:g} Vg={vg:g} Vd={vd:g} T={temp}', currents[2], currents[0])
        return currents

    def gate_check(self):
        import numpy as np
        allowance = 0.52e-9 if self.p == 'n' else 0.16e-9
        worst, split_max, count = 0.0, 0.0, 0
        gate_points=[]
        for temp in (-40,27,125):
            data = self.sim.dc(self.p, self.parameters, self.devices, temp=temp,
                               mesh=True, maximum=1.1, split=True)
            n = 221
            if len(data) != n*n or not np.isclose(abs(data[:,0]).max(),1.1):
                raise MeasurementError('GATE-1 mesh extent/point count mismatch')
            if temp == 27:
                self.meshes[temp] = data
            for i, length in enumerate(LENGTHS):
                source, drain, gate = (np.abs(data[:, 2+5*i+j]) for j in range(3))
                # 220 A/cm^2 * area in cm^2; separate finite split verification.
                ceiling = 220 * (length*1e-6*1e4) + allowance
                worst = max(worst,float(np.max(gate)/ceiling))
                split_max = max(split_max,float(np.max(np.abs(data[:,5+5*i:7+5*i]))))
                count += len(data)
                self.flag(f'GATE-1 L={length:g} T={temp}',gate,source)
                for index in set([int(np.argmax(gate/np.maximum(source,1e-300))),int(np.argmax(gate))]):
                    gate_points.append(self.record_gate([],length,data[index,0],data[index,1],data[index,2+5*i:5+5*i],temp,terminal='gate',note='gate-current check self-ratio; full-grid extreme'))
        self.check('GATE-1', worst <= 1, gate_points=gate_points,maximum_ceiling_ratio=worst,
                   maximum_split_A=split_max, points=count,
                   coverage='W=1um; L=0.05,1,2,10um; Vgs,Vds=0..1.1V step5mV; T=-40,27,125C')

    def geometry(self):
        import numpy as np
        v = self.values
        for key in ['G-01','G-03']:
            self.gates[key]={'status':'NOT_APPLICABLE','reason':'static card/oxide relation; no terminal-current extraction','points':[]}
        v['G-01'] = self.card_values.get('toxe', float('nan'))*1e9*3.9/self.card_values.get('epsrox',float('nan'))
        # Exact card check requires both the electrical thickness and permittivity.
        if not math.isclose(self.card_values.get('epsrox',0),3.9,rel_tol=2e-12):
            self.errors['G-01']=f'EPSROX={self.card_values.get("epsrox",0):.9g} differs from exact 3.9 by {abs(self.card_values.get("epsrox",0)-3.9):.9g}'
            v.pop('G-01',None)
        v['G-03'] = self.card_values['epsrox']*EPS0/self.card_values['toxe']*1e3
        devices=[{'l':1e-6,'w':10e-6},{'l':10e-6,'w':10e-6}]
        cap=self.sim.ac(self.p,self.parameters,devices,[(1,0)])[0]
        cinv=(cap[2]-cap[0])/(10e-6*9e-6)
        if cinv <= 0:
            raise ExtractionError('nonpositive differential-area Cinv')
        v['G-04']=float(cinv*1e3)
        v['G-02']=float(3.9*EPS0/cinv*1e9)
        dc=self.sim.point(self.p,self.parameters,devices,1,0)
        for i,device in enumerate(devices):
            self.record_gate(['G-02','G-04'],device,1,0,dc[3*i:3*i+3],note='DC bias diagnostic for AC capacitance, not channel transport')

    def iv(self, *, nominal_only=False):
        import numpy as np
        prefix = self.prefix
        for temp in ((27,) if nominal_only else TEMPERATURES):
            for vd in (0.05,1):
                try:
                    data=self.sim.dc(self.p,self.parameters,self.devices[:2],vd=vd,temp=temp)
                except MeasurementError as exc:
                    self.execution_errors.append(f'IV T={temp:g} C |Vds|={vd:g} V: '+str(exc)[-600:])
                    for group in ('S','L'):
                        self.iv_errors[(group,temp,vd)]=str(exc)[-600:]
                        if temp==27:
                            identifier=f'{prefix}-{group}-0{1 if vd==0.05 else 2}'
                            self.errors[identifier]=str(exc)[-600:]
                            self.error_kinds[identifier]='EXECUTION_ERROR'
                    continue
                vg=np.abs(data[:,0])
                for i,length in enumerate(LENGTHS[:2]):
                    current=np.abs(data[:,2+3*i:5+3*i])
                    group='S' if i==0 else 'L'
                    key=(group,temp,vd)
                    self.flag(f'IV {group} T={temp} Vd={vd}',current[:,2],current[:,0])
                    vt=self.cache_threshold(group,temp,vd,vg,current[:,0],current)
                    if vt is not None:
                        currents=[1e-7*1e-6/length,float(np.interp(vt,vg,current[:,1])),float(np.interp(vt,vg,current[:,2]))]
                        point=self.record_gate([],length,vt,vd,currents,temp,note='constant-current interpolation')
                        self.iv_gates[key]=point
                        if temp==27:self.gates[f'{prefix}-{group}-0{1 if vd==0.05 else 2}']=[point]
                    if vt is not None and temp==27:
                        identifier=f'{prefix}-{group}-0{1 if vd==0.05 else 2}'
                        self.values[identifier]=vt
                        self.details['extraction_points'].append({'kind':'Vth,'+str(vd),
                            'L_m':length,'temperature_C':temp,'Vgs_magnitude':vt,
                            'Vds_magnitude':vd,'Is_A':1e-7*1e-6/length,
                            'Ig_A':float(np.interp(vt,vg,current[:,2]))})
                    if temp==27 and vd==1:
                        off = data[0,2+3*i:5+3*i]
                        self.off_points[f'{prefix}-{group}-04'] = dict(
                            Is_A=float(off[0]), Id_A=float(off[1]),
                            Ig_A=float(off[2]), floor_A=CURRENT_FLOOR_A)
                        self.values[f'{prefix}-{group}-03']=float(current[-1,1]*1e6)
                        self.values[f'{prefix}-{group}-04']=float(current[0,0]*1e9)
                        self.record_gate([f'{prefix}-{group}-03'],length,vg[-1],vd,current[-1],terminal='drain')
                        self.record_gate([f'{prefix}-{group}-04'],length,vg[0],vd,current[0])
                        self.details[f'{group}_off_drain_nA']=float(current[0,1]*1e9)
                        for kind,index in (('Ioff',0),('Ion',-1)):
                            self.details['extraction_points'].append({'kind':kind,'L_m':length,
                                'temperature_C':temp,'Vgs_magnitude':float(vg[index]),
                                'Vds_magnitude':vd,'Is_A':float(current[index,0]),
                                'Id_A':float(current[index,1]),'Ig_A':float(current[index,2])})
        self.details['unbracketed_iv_conditions']=[{'geometry':g,'temperature_C':t,
            'Vds_magnitude':d,'cause':cause} for (g,t,d),cause in self.iv_errors.items()]
        for group in ('S','L'):
            base=f'{prefix}-{group}-'
            def dibl(group=group,base=base):
                vlin=self.required_iv(group,27,0.05)[2]
                vsat=self.required_iv(group,27,1)[2]
                self.values[base+'05']=(vlin-vsat)/0.95*1e3
                self.gates[base+'05']=[self.iv_gates[(group,27,d)] for d in (0.05,1)]
            self.safe([base+'05'],dibl)
            def subthreshold(group=group,base=base):
                vg,sat,vsat=self.required_iv(group,27,1)
                valid=(vg[1:-1]<=vsat)&(sat[:-2,0]>0)&(sat[2:,0]>sat[:-2,0])
                slope=(np.log10(np.maximum(sat[2:,0],1e-300))-np.log10(np.maximum(sat[:-2,0],1e-300)))/0.01
                if not np.any(valid):
                    raise ExtractionError('SS has no valid subthreshold stencil')
                self.values[base+'06']=float(1e3/np.max(slope[valid]))
                indexes=np.flatnonzero(valid)+1
                at=int(indexes[np.argmax(slope[valid])])
                for j in (at-1,at,at+1):
                    self.record_gate([base+'06'],LENGTHS[0 if group=='S' else 1],vg[j],1,sat[j],note='SS 10mV central stencil')
                self.details['extraction_points'].append({'kind':'SS','L_m':LENGTHS[0 if group=='S' else 1],
                    'Vgs_magnitude':float(vg[at]),'Vds_magnitude':1,'temperature_C':27,
                    'Is_A':float(sat[at,0]),'Id_A':float(sat[at,1]),'Ig_A':float(sat[at,2])})
            self.safe([base+'06'],subthreshold)
            if nominal_only:
                continue
            def thermal(group=group,base=base):
                thresholds=[self.required_iv(group,t,0.05)[2] for t in TEMPERATURES]
                identifier=base+('07' if group=='S' else '09')
                self.values[identifier]=float(np.polyfit(TEMPERATURES,thresholds,1)[0]*1e3)
                self.gates[identifier]=[self.iv_gates[(group,t,0.05)] for t in TEMPERATURES]
            self.safe([base+('07' if group=='S' else '09')],thermal)
        mobility_rows = [prefix+'-L-07'] if nominal_only else [prefix+'-L-07', prefix+'-L-08']
        self.safe(mobility_rows, lambda: self.mobility(nominal_only=nominal_only))

    def mobility(self, *, nominal_only=False):
        import numpy as np
        mobility={}; ext_values={}
        cinv=self.required_value('G-04')*1e-3
        for temp in ((27,) if nominal_only else TEMPERATURES):
            def extract(temp=temp):
                vg,lin,vt=self.required_iv('L',temp,0.05)
                gm=(lin[2:,0]-lin[:-2,0])/0.01
                index=int(np.argmax(gm))+1
                if gm[index-1]<=0:
                    raise ExtractionError('nonpositive max-gm')
                ext=float(vg[index]-lin[index,0]/gm[index-1]);ext_values[str(temp)]=ext
                bias=vt+0.3
                currents=self.point(1e-6,bias,0.05,temp)
                source=currents[0]
                identifiers=[self.prefix+'-L-08']+([self.prefix+'-L-07'] if temp==27 else [])
                self.record_gate(identifiers,1e-6,bias,0.05,currents,temp)
                for j in (index-1,index,index+1):
                    self.record_gate(identifiers,1e-6,vg[j],0.05,lin[j],temp,note='max-gm extrapolation stencil')
                qinv=cinv*(bias-ext-0.025)
                if qinv<=0:
                    raise ExtractionError('nonpositive inversion charge')
                mobility[temp]=float(source/(qinv*0.05)*1e4)
            self.safe([self.prefix+'-L-'+('07' if temp==27 else '08')],extract)
        if 27 in mobility:self.values[self.prefix+'-L-07']=mobility[27]
        self.details['Vth_ext_V']=ext_values
        if nominal_only:
            return
        if len(mobility)==len(TEMPERATURES):
            self.values[self.prefix+'-L-08']=float(-np.polyfit(np.log((np.array(TEMPERATURES)+273.15)/300.15),np.log([mobility[t] for t in TEMPERATURES]),1)[0])
        if len(mobility)!=len(TEMPERATURES) and self.prefix+'-L-08' not in self.errors:
            self.errors[self.prefix+'-L-08']='requires mobility at all five U2 temperatures; missing '+','.join(str(t) for t in TEMPERATURES if t not in mobility)
            self.error_kinds[self.prefix+'-L-08']='DEPENDENCY_FAIL'

    def ft(self):
        import numpy as np
        biases=[(float(x),1) for x in np.linspace(0.2,1,33)]
        caps=self.sim.ac(self.p,self.parameters,self.devices[:2],biases)
        for i,group in enumerate(('S','L')):
            identifier=f'{self.prefix}-{group}-'+('08' if group=='S' else '12')
            def extract(i=i,identifier=identifier):
                samples=[];stencils=[]
                for j,(vg,vd) in enumerate(biases):
                    plus=self.point(LENGTHS[i],vg+0.0005,vd)
                    minus=self.point(LENGTHS[i],vg-0.0005,vd)
                    gm=(plus[1]-minus[1])/0.001
                    cgg=caps[j][2*i]
                    samples.append((vg,float(gm),float(cgg)))
                    stencils.append((minus,plus))
                self.details[identifier+'_samples']=[{'Vgs_magnitude':v,'gm_S':g,'Cgg_F':c} for v,g,c in samples]
                try:
                    self.values[identifier]=ft_peak(samples)
                    peak=max(range(len(samples)),key=lambda j:samples[j][1]/samples[j][2])
                    bias=samples[peak][0]
                    self.record_gate([identifier],LENGTHS[i],bias,1,self.point(LENGTHS[i],bias,1),terminal='drain',note='fT peak')
                    for v,c in zip((bias-0.0005,bias+0.0005),stencils[peak]):
                        self.record_gate([identifier],LENGTHS[i],v,1,c,terminal='drain',note='fT drain-gm stencil')
                except ExtractionError as exc:
                    raise ExtractionError(f'L={LENGTHS[i]:g} m, |Vds|=1 V: '+str(exc)) from exc
            self.safe([identifier],extract)

    def parasitics(self, *, exchanged=False):
        prefix=self.prefix
        options = {'exchanged': True} if exchanged else {}
        def overlap():
            transfer=self.sim.ac(self.p,self.parameters,[{'l':0.05e-6}],[(0,0)],excitation='drain',**options)[0]
            self.values[prefix+'-P-02']=float(-transfer[0]*1e15)
            self.record_gate([prefix+'-P-02'],0.05e-6,0,0,self.point(0.05e-6,0,0),note='DC bias diagnostic for AC capacitance')
        self.safe([prefix+'-P-02'],overlap)
        devices=[{'l':0.05e-6,'w':1e-6,'ad':1e-12,'as':1e-12,'pd':10e-6,'ps':10e-6},
                 {'l':0.05e-6,'w':1e-6,'ad':2e-12,'as':1e-12,'pd':10e-6,'ps':10e-6},
                 {'l':0.05e-6,'w':1e-6,'ad':1e-12,'as':1e-12,'pd':20e-6,'ps':10e-6},
                 {'l':0.05e-6,'w':1e-6,'ad':1e-12,'as':1e-12,'pd':11e-6,'ps':10e-6},
                 {'l':0.05e-6,'w':2e-6,'ad':1e-12,'as':1e-12,'pd':12e-6,'ps':10e-6}]
        def junctions():
            cap=self.sim.ac(self.p,self.parameters,devices,[(0,0)],excitation='drain',**options)[0]
            dc=self.sim.point(self.p,self.parameters,devices,0,0)
            for i,device in enumerate(devices):
                ids=[prefix+'-P-'+row for row,indices in [('03',(0,1)),('04',(0,2)),('05',(3,4))] if i in indices]
                self.record_gate(ids,device,0,0,dc[3*i:3*i+3],note='DC bias diagnostic for junction AC difference')
            self.values[prefix+'-P-03']=float((cap[3]-cap[1])*1e15)
            self.values[prefix+'-P-04']=float((cap[5]-cap[1])*1e15/10)
            # The width derivative uses PD=W+10um: the isolation perimeter
            # stays fixed while the gate-facing perimeter increases with W.
            if prefix+'-P-02' in self.values:
                self.values[prefix+'-P-05']=float((cap[9]-cap[7])*1e15-self.values[prefix+'-P-02'])
            else:
                self.errors[prefix+'-P-05']='Cov required by junction-width subtraction is unavailable'
        self.safe([prefix+'-P-03',prefix+'-P-04',prefix+'-P-05'],junctions)
        def gate_density():
            point=self.point(1e-6,1,0)
            self.values[prefix+'-P-01']=float(point[2]/1e-8)
            self.record_gate([prefix+'-P-01'],1e-6,1,0,point,terminal='gate',note='Jg measures gate current; Ig/I is self-ratio')
        self.safe([prefix+'-P-01'],gate_density)

    def resistance(self):
        import numpy as np
        lengths=np.array([0.05,0.1,0.2])
        lines=[]
        for vg in (1,0.8):
            curr=np.abs(self.sim.point(self.p,self.parameters,[{'l':float(l)*1e-6} for l in lengths],vg,0.05))
            for i,length in enumerate(lengths):
                self.record_gate([self.prefix+'-S-09'],float(length)*1e-6,vg,0.05,curr[3*i:3*i+3],terminal='drain',note='Rtot-vs-L')
            r=0.05/curr[1::3]
            lines.append(np.polyfit(lengths,r,1))
        if abs(lines[0][0]-lines[1][0])<1e-10:
            raise ExtractionError('Rtot-vs-L lines have no finite intersection')
        intersection=(lines[1][1]-lines[0][1])/(lines[0][0]-lines[1][0])
        self.values[self.prefix+'-S-09']=float(lines[0][0]*intersection+lines[0][1])
        self.details['Rsd_intersection_L_um']=float(intersection)
        self.details['Rsd_line_coefficients']=[line.tolist() for line in lines]

    def flicker(self):
        import numpy as np
        vt=self.required_value(self.prefix+'-L-01')
        maximum=min(0.6,1-vt)
        overdrive=np.arange(0.1,maximum+1e-9,0.05)
        if len(overdrive)<3:
            raise ExtractionError('flicker window contains fewer than 3 points')
        biases=[float(vt+x) for x in overdrive]
        noise=self.sim.noise(self.p,self.parameters,biases)
        x=[];y=[];ids=[];sid=[]
        for bias,spectrum in zip(biases,noise):
            center=self.point(1e-6,bias,bias)
            self.record_gate([self.prefix+'-L-10'],1e-6,bias,bias,center,terminal='drain',note='flicker window')
            plus=self.point(1e-6,bias+0.0005,bias)
            minus=self.point(1e-6,bias-0.0005,bias)
            for v,c in [(bias-0.0005,minus),(bias+0.0005,plus)]:
                self.record_gate([self.prefix+'-L-10'],1e-6,v,bias,c,terminal='drain',note='flicker drain-gm stencil')
            gm=(plus[1]-minus[1])/0.001
            spectral=float(spectrum[0,1])
            if gm<=0 or spectral<=0:
                raise ExtractionError('nonpositive flicker gm or PSD')
            x.append(center[1]/gm);y.append(math.sqrt(spectral)/gm)
            ids.append(center[1]);sid.append(spectral)
        slope,intercept=np.polyfit(x,y,1)
        if intercept<=0:
            raise ExtractionError('nonpositive flicker straight-line intercept')
        self.values[self.prefix+'-L-10']={'S_fb':float(intercept**2),'omega':float(slope/intercept)}
        self.details['noise_Id_exponent']=float(np.polyfit(np.log(ids),np.log(sid),1)[0])

    def spectral_exponent(self):
        full=self.sim.noise(self.p,self.parameters,[1],spectrum=True)[0]
        self.values[self.prefix+'-L-11']=af_extract(full[:,0],full[:,1])
        self.record_gate([self.prefix+'-L-11'],1e-6,1,1,self.point(1e-6,1,1),terminal='drain',note='AF spectrum bias')

    def physical(self):
        import numpy as np
        mesh=self.meshes.get(27)
        if mesh is None:
            raise DependencyError('requires nominal full DC mesh from GATE-1')
        n=221
        for i,length in enumerate(LENGTHS):
            current=np.abs(mesh[:,2+5*i]).reshape(n,n)[:201,:201]
            # Outer sweep is Vd, inner sweep is Vg. Numerical current floor is
            # explicitly stated, never used to hide an extraction failure.
            floor=CURRENT_FLOOR_A
            def meshpoint(row,col,terminal='source'):
                index=int(row)*n+int(col)
                return self.record_gate([],length,col*0.005,row*0.005,mesh[index,2+5*i:5+5*i],terminal=terminal)
            gate=np.abs(mesh[:,4+5*i]).reshape(n,n)[:201,:201]
            worst_index=np.unravel_index(int(np.argmax(gate/np.maximum(current,1e-300))),current.shape)
            worst_gate=meshpoint(*worst_index)
            dgate=np.diff(current,axis=1);ddrain=np.diff(current,axis=0)
            scale=max(float(current.max()),floor)
            gr,gc=np.unravel_index(int(np.argmin(dgate)),dgate.shape)
            dr,dc=np.unravel_index(int(np.argmin(ddrain)),ddrain.shape)
            self.check(f'monotonic-{length:g}',bool(np.all(dgate>=-floor) and np.all(ddrain>=-floor)),
                       gate_points=[meshpoint(gr,gc),meshpoint(gr,gc+1),meshpoint(dr,dc),meshpoint(dr+1,dc),worst_gate],
                       L_m=length,current_floor_A=floor,minimum_dIs_dVg_step_A=float(dgate.min()),
                       minimum_dIs_dVd_step_A=float(ddrain.min()))
            gm=(current[:,2:]-current[:,:-2])/0.01
            ratio=gm/np.maximum(current[:,1:-1],1e-300)
            mask=current[:,1:-1]>floor
            peak=float(np.max(ratio[mask])) if np.any(mask) else math.inf
            pr,pc=np.unravel_index(int(np.argmax(np.where(mask,ratio,-math.inf))),ratio.shape);pc+=1
            self.check(f'gm-over-Is-{length:g}',peak<=1.602176634e-19/(1.380649e-23*300.15),
                       gate_points=[meshpoint(pr,pc-1),meshpoint(pr,pc),meshpoint(pr,pc+1)],
                       maximum_per_V=peak,current_floor_A=floor)
            # Refine each full Vgs line and Vds line at the midpoint of the
            # largest derivative change. h and h/2 must agree within 1%.
            worst=0.0;derivative_gates=[]
            for axis in (0,1):
                derivative=np.diff(current,axis=axis)/0.005
                curvature=np.abs(np.diff(derivative,axis=axis))
                row,col=np.unravel_index(int(np.argmax(curvature)),curvature.shape)
                vg=(col+1)*0.005 if axis==1 else col*0.005
                vd=(row+1)*0.005 if axis==0 else row*0.005
                estimates=[]
                for h in (0.005,0.0025):
                    pv,pd=vg+(h if axis==1 else 0),vd+(h if axis==0 else 0)
                    mv,md=vg-(h if axis==1 else 0),vd-(h if axis==0 else 0)
                    plus_current=self.point(length,pv,pd);minus_current=self.point(length,mv,md)
                    derivative_gates += [self.record_gate([],length,pv,pd,plus_current),self.record_gate([],length,mv,md,minus_current)]
                    plus=plus_current[0];minus=minus_current[0]
                    estimates.append((plus-minus)/(2*h))
                relative=abs(estimates[0]-estimates[1])/max(abs(estimates[1]),scale*1e-7)
                worst=max(worst,relative)
            self.check(f'derivative-continuity-{length:g}',worst<=0.01,gate_points=derivative_gates,
                       maximum_relative_refinement_error=worst,
                       coverage='h=5/2.5mV at maximum-curvature points for gm and gds; full grid finite')
            # At zero drain bias, interchange source/drain must preserve the
            # terminal magnitudes for this symmetric zero-junction geometry.
            points=np.abs(mesh[:n,2+5*i:5+5*i])
            relative=float(np.max(np.abs(points[:,0]-points[:,1])))
            at=int(np.argmax(np.abs(points[:,0]-points[:,1])))
            self.check(f'source-drain-zero-{length:g}',relative<=1e-15+scale*1e-7,
                       gate_points=[meshpoint(0,at),meshpoint(0,at,'drain'),worst_gate],
                       maximum_difference_A=relative,ceiling_A=1e-15+scale*1e-7)
        for group in ('S','L'):
            value=self.values.get(f'{self.prefix}-{group}-'+('07' if group=='S' else '09'))
            self.check('temperature-sign-'+group,value is not None and value<0,
                       gate_points=self.gates.get(f'{self.prefix}-{group}-'+('07' if group=='S' else '09')),slope_mV_K=value)
        allowance=0.52 if self.p=='n' else 0.16
        for group in ('S','L'):
            source=self.values.get(f'{self.prefix}-{group}-04')
            drain=self.details.get(group+'_off_drain_nA')
            excess=drain-source if source is not None and drain is not None else math.inf
            points=self.gates.get(f'{self.prefix}-{group}-04',[])
            if points and drain is not None:points=points+[{**points[0],'I_A':drain*1e-9,'terminal':'drain'}]
            self.check('OFF-1-'+group,excess<=allowance,gate_points=points,excess_nA=excess,ceiling_nA=allowance)
        # Velocity implied by measured terminal charge transport, independent
        # of the fitted VSAT coefficient; qinv is the source OP inversion charge.
        self.details['fitted_vsat_cm_s']=self.card_values.get('vsat',0)*100
        self.details['implied_effective_velocity_cm_s']=self.effective_velocity()
        ceiling=1.6e7 if self.p=='n' else 1e7
        velocity_points=sum([self.gates.get(self.prefix+'-'+key,[]) for key in ['S-03','S-09','S-02']],[])
        self.check('injection-velocity',self.details['implied_effective_velocity_cm_s']<=ceiling,gate_points=velocity_points,
                   value_cm_s=self.details['implied_effective_velocity_cm_s'],ceiling_cm_s=ceiling)

    def effective_velocity(self):
        # U2 2.8.1 charge-control comparison: I/(W*Cinv*Vov), including
        # measured Rsd source drop and max-gm threshold. This is an effective
        # terminal transport velocity, not a simulator internal carrier velocity.
        ion=self.required_value(self.prefix+'-S-03')*1e-6
        rs=self.required_value(self.prefix+'-S-09')/2
        vt=self.required_iv('S',27,1)[2]
        q=self.required_value('G-04')*1e-3*(1-ion*rs-vt)
        if q<=0:
            raise ExtractionError('nonpositive charge for effective velocity')
        return float(ion/(1e-6*q)*100)

    def analog(self):
        for index,length in enumerate((0.05e-6,0.1e-6,0.2e-6,0.5e-6)):
            ids=[f'{self.prefix}-A-{index+offset:02d}' for offset in (1,5,9)]
            def run(length=length,index=index,ids=ids):
                import numpy as np
                data=self.sim.dc(self.p,self.parameters,[{'l':length}],vd=0.5)
                bias=threshold(np.abs(data[:,0]),np.abs(data[:,2]),1e-6*1e-6/length)
                center=self.point(length,bias,0.5)
                derivatives=[]
                for h in (0.001,0.0005):
                    gm=(self.point(length,bias+h,0.5)[0]-self.point(length,bias-h,0.5)[0])/(2*h)
                    gds=(self.point(length,bias,0.5+h)[0]-self.point(length,bias,0.5-h)[0])/(2*h)
                    derivatives.append((gm,gds))
                for coarse,fine in zip(*derivatives):
                    if fine<=0 or abs(coarse-fine)>0.01*abs(fine):
                        raise ExtractionError('analog derivative h/h2 convergence exceeds 1%')
                gm,gds=derivatives[1]
                self.reported[ids[0]]={'value':float(gm/gds),'gm_over_Is':float(gm/center[0])}
                self.reported[ids[1]]={'value':float(center[0]/gds),'intercept_V':float(center[0]/gds-0.5)}
                sat=self.sim.dc(self.p,self.parameters,[{'l':length}],vd=1)
                vt=threshold(np.abs(sat[:,0]),np.abs(sat[:,2]),1e-7*1e-6/length)
                self.reported[ids[2]]={'value':vt-self.required_value(self.prefix+'-L-02')}
            self.safe(ids,run)
            for identifier in ids:
                self.reported.setdefault(identifier,{'value':None,'error':self.errors.get(identifier,'measurement error')})

    def run(self, include_analog=True):
        p=self.prefix
        self.safe(['GATE-1'],self.gate_check)
        if 'GATE-1' not in self.checks:
            self.check('GATE-1',False,cause=self.errors.get('GATE-1','measurement error'))
        self.safe(['G-01','G-02','G-03','G-04'],self.geometry)
        self.safe([f'{p}-{g}-{i:02d}' for g,end in (('S',7),('L',9)) for i in range(1,end+1)],self.iv)
        self.safe([p+'-S-08',p+'-L-12'],self.ft)
        self.safe([f'{p}-P-{i:02d}' for i in range(1,6)],self.parasitics)
        self.safe([p+'-S-09'],self.resistance)
        self.safe([p+'-L-10'],self.flicker)
        self.safe([p+'-L-11'],self.spectral_exponent)
        self.safe(['physical'],self.physical)
        if 'physical' in self.errors:
            self.check('physical-measurement',False,cause=self.errors['physical'])
        if include_analog:
            self.analog()
        return {'measurements':self.values,'errors':self.errors,'error_kinds':self.error_kinds,'execution_errors':self.execution_errors,'physical':self.checks,
                'reported':self.reported,'gate_points':self.gates,'details':self.details,'simulator_calls':self.sim.calls}
