# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build route rectangles and reject same-layer contact between different nets."""
from collections import defaultdict


class Routing:
    def __init__(self, inputs, die):
        self.inputs = inputs
        self.die = die
        self.geometry = defaultdict(list)
        self.occupied = defaultdict(list)

    def occupy(self, net, layer, box):
        left, bottom, right, top = box
        if left < 0 or bottom < 0 or right > self.die[0] or top > self.die[1]:
            raise ValueError(f'{net}: route outside die on {layer} at {box}')
        for other, (x1, y1, x2, y2) in self.occupied[layer]:
            if other != net and left <= x2 and right >= x1 and bottom <= y2 and top >= y1:
                raise ValueError(f'Two nets {net} and {other} on one point of {layer} '
                                 f'at {(max(left, x1), max(bottom, y1))}')
        self.occupied[layer].append((net, box))

    def add(self, net, layer, box):
        self.occupy(net, layer, box)
        self.geometry[net].append((layer, box))

    def path(self, net, points, segments, ends, width_multiple=1, via_cuts=1):
        grid = int(self.inputs.grid)
        for p, q, metal in zip(points[:-1], points[1:], segments, strict=True):
            width = int(self.inputs.value('width', metal)) * width_multiple
            low = width // (2 * grid) * grid
            high = width - low
            self.add(net, metal, (min(p[0], q[0])-low, min(p[1], q[1])-low,
                                  max(p[0], q[0])+high, max(p[1], q[1])+high))
        sequence = [ends[0], *segments, ends[1]]
        for (x, y), a, b in zip(points, sequence[:-1], sequence[1:], strict=True):
            if a != b:
                low, high = sorted((int(a[5:]), int(b[5:])))
                for layer, (x1, y1, x2, y2) in self.stack(low, high, via_cuts):
                    # Preserve the pin track width beside a tight M2 dogleg.
                    # Via1 needs opposite enclosures, supplied along Y.
                    if (layer == 'metal2' and (low, high, via_cuts) == (1, 2, 1)
                            and ((x, y) == points[-1] and ends[1] == layer and points[-2][0] == x
                                 or (x, y) == points[0] and ends[0] == layer and points[1][0] == x)):
                        x2 = int(self.inputs.value('width', layer)) // 2
                        x1 = -x2
                    self.add(net, layer, (x+x1, y+y1, x+x2, y+y2))

    def _centered_landing(self, metal, boxes):
        cut_layers = {cut for cut, _ in boxes}
        enclosures = (self.inputs.rule_dbu(rule) for rule in self.inputs.rules
                      if rule['kind'] in ('enclosure', 'enclosure_two_opposite_sides')
                      and metal in rule['layers']
                      and cut_layers.intersection(rule.get('relative_to', ())))
        margin = int(max(enclosures, default=0))
        width = int(self.inputs.value('width', metal))
        grid = int(self.inputs.grid)

        def expand(low, high):
            deficit = max(0, width - (high - low))
            # Round toward the right and top by one grid step when needed, as in path().
            before = deficit // (2 * grid) * grid
            return low - before, high + (deficit - before)

        x1, x2 = expand(min(box[0] for _, box in boxes) - margin,
                        max(box[2] for _, box in boxes) + margin)
        y1, y2 = expand(min(box[1] for _, box in boxes) - margin,
                        max(box[3] for _, box in boxes) + margin)
        return x1, y1, x2, y2

    def stack(self, low, high, via_cuts=1):
        # Center each row separately so a narrow landing also reaches the
        # waypoint when the next level needs a wider cut.
        landings = defaultdict(list)
        cuts = []
        grid = int(self.inputs.grid)
        stack = self.inputs.stack
        start = next(i for i, row in enumerate(stack) if row.get('layer') == f'metal{low}')
        end = next(i for i, row in enumerate(stack) if row.get('layer') == f'metal{high}')
        for i in range(start + 1, end, 2):
            cut = stack[i]['via_layer']
            width = int(self.inputs.value('cut_size', cut))
            offset = width // (2*grid) * grid
            pitch = width + int(self.inputs.value('space', cut))
            span = width + (via_cuts - 1) * pitch
            if span > self.die[0]:
                raise ValueError(f'{cut}: row of {via_cuts} cuts exceeds die width')
            left = -(span // (2*grid) * grid)
            for column in range(via_cuts):
                x = left + column * pitch
                box = (x, -offset, x + width, width - offset)
                cuts.append((cut, box))
                for neighbor in (stack[i-1], stack[i+1]):
                    landings[neighbor['layer']].append((cut, box))
        return cuts + [(metal, self._centered_landing(metal, boxes))
                       for metal, boxes in landings.items()]
