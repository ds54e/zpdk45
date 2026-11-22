# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact junction allocation from the dimensions used to draw each strip."""
from fractions import Fraction


def decimal(value):
    """Render a terminating rational exactly, without context rounding."""
    value = Fraction(value)
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        twos += 1
        denominator //= 2
    while denominator % 5 == 0:
        fives += 1
        denominator //= 5
    if denominator != 1:
        raise ValueError('Junction value has no exact decimal representation')
    places = max(twos, fives)
    integer = value.numerator * 2**(places-twos) * 5**(places-fives)
    sign = '-' if integer < 0 else ''
    digits = str(abs(integer)).zfill(places+1)
    return sign + ((digits[:-places]+'.'+digits[-places:]).rstrip('0').rstrip('.')
                   if places else digits)


def divide(area, isolation, gates):
    """One/two terminals use equal shares; larger regions use gate weights."""
    if area <= 0 or isolation < 0 or not gates or any(g <= 0 for g in gates):
        raise ValueError('Missing or invalid drawn diffusion')
    weights = ([Fraction(1, len(gates))]*len(gates) if len(gates) <= 2 else
               [Fraction(g, sum(gates)) for g in gates])
    return [(area*w, isolation*w+g) for w,g in zip(weights,gates)]


def strip(box, gates, length, identities, dbu_nm):
    """Return identity, AS, AD, PS, PD in SI as exact decimal strings."""
    x1,y1,x2,y2 = box
    width = y2-y1
    edges = [x1, *(v for gx in gates for v in (gx,gx+length)), x2]
    assigned = {identity:{} for identity in identities}
    scale = dbu_nm / 10**9
    for index in range(len(gates)+1):
        span = edges[2*index+1]-edges[2*index]
        terminals = ([] if index == 0 else [(identities[index-1], 'D')])
        terminals += ([] if index == len(gates) else [(identities[index], 'S')])
        isolation = 2*(span+width)-len(terminals)*width
        for (identity, terminal),(area,perimeter) in zip(
                terminals, divide(span*width,isolation,[width]*len(terminals)), strict=True):
            assigned[identity]['A'+terminal] = decimal(area*scale**2)
            assigned[identity]['P'+terminal] = decimal(perimeter*scale)
    return tuple((identity, *(assigned[identity][key] for key in ('AS','AD','PS','PD')))
                 for identity in identities)
