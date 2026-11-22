# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Boundary-integral collocation for wires over a dielectric film on ground.

For a line charge the radial Gauss flux is constant, giving -log(distance)
in units of 1/(2 pi epsilon). With lateral Fourier wavenumber k, the lower
film potential is proportional to sinh(k*(z+depth)) to vanish on ground.
Matching potential and normal displacement at z=0 gives the reflection
factor (r-u)/(1-r*u), r=(eps_top-eps_film)/(eps_top+eps_film), u=exp(-2kd).
Its geometric series is a charge of weight r mirrored in z=0, followed by
charges -(1-r*r)*r**j another 2*(j+1)*depth below that image. The total
image charge is -1, fixing the arbitrary logarithmic potential constant.
The remote domain is infinite. No field mesh or extracted matrix is input.
"""
import math

import numpy as np
from scipy.constants import epsilon_0
from scipy.linalg import solve


def panels(wires, levels, divisions):
    result = []
    t = (1-np.cos(np.linspace(0,math.pi,divisions+1)))/2
    for i,(layer,left,right) in enumerate(wires):
        bottom,top = levels[layer]
        corners = [(left,bottom),(right,bottom),(right,top),(left,top)]
        for (x,z),(xx,zz) in zip(corners,corners[1:]+corners[:1]):
            xnodes = x+(xx-x)*t
            znodes = z+(zz-z)*t
            result.extend(zip((xnodes[:-1]+xnodes[1:])/2, (znodes[:-1]+znodes[1:])/2,
                              np.abs(np.diff(xnodes))+np.abs(np.diff(znodes)),
                              [z==zz]*divisions,[i]*divisions))
    return np.array(result).T


def log_panel(parallel, perpendicular, lengths):
    """Exact mean of log(radius) along each constant-charge straight panel."""
    h = abs(perpendicular)
    def primitive(s):
        radius = np.hypot(s,h)
        return s*np.log(np.maximum(radius,np.finfo(float).tiny))-s+h*np.arctan2(s,h)
    return (primitive(parallel+lengths/2)-primitive(parallel-lengths/2))/lengths


def reference(wires, stack, divisions):
    # Only the physical input and the unit system are common to the two methods.
    rows = stack['rows']
    levels = {r['name']:(r['bottom_nm']['value'],r['top_nm']['value'])
              for r in rows if r['type']=='conductor'}
    eps, = {r['eps_r']['value'] for r in rows}
    oxide = stack['field_oxide_reference']
    depth = oxide['depth_nm']['value']
    film = oxide['eps_r']['value']
    reflection = (eps-film)/(eps+film)
    x,z,lengths,horizontal,index = panels(wires,levels,divisions)
    dx = x[:,None]-x
    def kernel(dz):
        return log_panel(np.where(horizontal,dx,dz),np.where(horizontal,dz,dx),lengths)
    potential = -kernel(z[:,None]-z)
    mirror = z[:,None]+z
    potential -= reflection*kernel(mirror)
    weight = 1-reflection**2
    n = 1
    while abs(weight) > np.finfo(float).eps:
        potential += weight*kernel(mirror+2*n*depth)
        weight *= reflection
        n += 1
    ports = np.eye(len(wires))[index.astype(int)]
    charge = solve(potential,ports)
    return (ports.T@charge)*(2*math.pi*eps*epsilon_0)
