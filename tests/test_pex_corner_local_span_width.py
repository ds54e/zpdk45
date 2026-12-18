# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Release 6.0 corner end faces are not width lookups; plates, rails and bumps keep theirs."""
import random
import unittest
from unittest.mock import patch

from generators.pex import capacitance
from generators.pex.capacitance import Shape, extract, grouped_geometry
from generators.pex.coefficients import Coefficients
from generators.pex.rules import field_range_nm

RELEASE = (6, 0)
EDGE_PIECES = capacitance._edge_pieces
WIDE = 'metal1: edge width beyond verified extrapolation range'
NEIGHBOUR = 'metal1: neighbour width beyond verified extrapolation range'
TAP_FLOOR = 2.5e-16
CASES = (('metal1', 65, (30000, 33280, 33281, 37000, 38000)),
         ('metal2', 70, (30000, 35840, 35841, 37000)))


_TABLES = []


def shared_tables():
    """One coefficient table set for the whole module; building it dominates a small extraction."""
    if not _TABLES:
        _TABLES.append(Coefficients())
    return _TABLES[0]


class Recorder:
    """Delegate to the coefficient tables and remember every isolated and pair width."""

    def __init__(self):
        self.base = shared_tables()
        self.widths = []
        self.pairs = []

    def __getattr__(self, name):
        return getattr(self.base, name)

    def isolated(self, layer, width, *args, **kwargs):
        self.widths.append((layer, width))
        return self.base.isolated(layer, width, *args, **kwargs)

    def pair(self, layer, width, other, *args, **kwargs):
        self.pairs.append((layer, width, other))
        return self.base.pair(layer, width, other, *args, **kwargs)


def outline(kind, layer, w, n):
    """One-net straight wire, equal or unequal L, or T whose legs are n long."""
    if kind == 'straight':
        rects = [(0, 0, n, w)]
    elif kind == 'L':
        rects = [(0, 0, n, w), (0, 0, w, n)]
    elif kind == 'unequal L':
        rects = [(0, 0, n+1000, w), (0, 0, w, n)]
    else:
        rects = [(0, 0, 2*n, w), (n, 0, n+w, n)]
    return [Shape('a', layer, rect) for rect in rects]


def extract_all(shapes, extra_layers=()):
    provider = Recorder()
    order = sorted({s.layer for s in shapes} | set(extra_layers), key=lambda name: int(name[5:]))
    result, report = extract(shapes, provider, 'sub', order, kit_version=RELEASE)
    return provider, result, report


def run(shapes, extra_layers=()):
    provider, _, report = extract_all(shapes, extra_layers)
    return provider.widths, report


def total(report, net='a'):
    return sum(row['farads'] for row in report['components'] if net in (row['a'], row['b']))


def piece_list(shapes, layer, **where):
    items = grouped_geometry(shapes, [layer], ())[layer]
    field = field_range_nm(Coefficients().environment(layer, 'substrate', 'open')[2].thickness)
    edge = next(e for e in capacitance.edges(items) if all(getattr(e, k) == v for k, v in where.items()))
    return EDGE_PIECES(items, edge, field)


def merged_run_pieces(items, edge, field_range):
    """The previous change: merged same-extent spans, each judged by its own length."""
    pieces = EDGE_PIECES(items, edge, 0)
    return [capacitance._Piece(p.low, p.high, p.width, p.high-p.low,
                               p.width > p.high-p.low and p.high-p.low < field_range) for p in pieces]


def whole_edge_pieces(items, edge, field_range):
    """The extractor before that: every piece judged by the whole physical edge."""
    run = edge.high-edge.low
    return [capacitance._Piece(p.low, p.high, p.width, run, p.width > run and run < field_range)
            for p in EDGE_PIECES(items, edge, 0)]


def tapped_rail():
    rail = [Shape('a', 'metal1', (0, 0, 5700, 130))]
    return rail + [Shape('a', 'metal1', (60+190*k, 130, 125+190*k, 330)) for k in range(30)]


def plate_with(extra):
    return [Shape('a', 'metal1', (0, 0, 40000, 50000)), Shape('a', 'metal1', extra)]


class CornerLocalSpanTests(unittest.TestCase):
    def test_corner_faces_never_request_a_leg_length_as_a_width(self):
        for layer, w, lengths in CASES:
            for kind in ('straight', 'L', 'unequal L', 'T'):
                for n in lengths:
                    with self.subTest(layer=layer, kind=kind, length=n):
                        provider, _, report = extract_all(outline(kind, layer, w, n))
                        self.assertEqual(report['notices'], [])
                        self.assertEqual({width for _, width in provider.widths}, {w})
                        self.assertEqual(provider.pairs, [])

    def test_the_previous_whole_edge_span_reports_the_corner_lengths(self):
        # Negative control: the recorded widths and notices are sensitive to the span.
        with patch.object(capacitance, '_edge_pieces', whole_edge_pieces):
            widths, report = run(outline('L', 'metal1', 65, 37000))
            self.assertIn(('metal1', 37000), widths)
            self.assertEqual(report['notices'], [WIDE])
            widths, report = run(outline('T', 'metal2', 70, 37000))
            self.assertIn(('metal2', 37000), widths)

    def test_other_layers_do_not_shorten_a_same_layer_span(self):
        pad = [Shape('A', 'metal1', (0, 0, 2000, 2000))]
        cross = [Shape('B', 'metal2', (900, -3000, 970, 5000))]
        grouped = grouped_geometry(pad + cross, ['metal1', 'metal2'], ())
        field = field_range_nm(Coefficients().environment('metal1', 'substrate', 'open')[2].thickness)
        for edge in capacitance.edges(grouped['metal1']):
            self.assertEqual(EDGE_PIECES(grouped['metal1'], edge, field),
                             [capacitance._Piece(0, 2000, 2000, 2000, False)])
        widths, report = run(pad + cross)
        metal1 = [width for layer, width in widths if layer == 'metal1']
        self.assertTrue(metal1)
        self.assertEqual(set(metal1), {2000})
        self.assertEqual(report['notices'], [])
        # The crossing wire still splits and fully fringes the pad edges.
        alone = run(pad)[1]['components']
        crossed = run(pad + cross)[1]['components']
        self.assertGreater(len(crossed), len(alone))
        fringe = sum(row['farads'] for row in alone if row['kind'] == 'fringe')
        self.assertGreater(sum(row['farads'] for row in crossed if row['a'] == 'A' and row['kind'] == 'fringe'),
                           .5*fringe)

    def test_an_l_corner_splits_into_a_skipped_corner_and_a_leg(self):
        pieces = piece_list(outline('L', 'metal1', 65, 37000), 'metal1', axis=1, coordinate=0)
        self.assertEqual(pieces, [capacitance._Piece(0, 65, 37000, 65, True),
                                  capacitance._Piece(65, 37000, 65, 37000, False)])

    def test_genuinely_wide_plates_still_report_the_edge_width(self):
        for rect in ((0, 0, 40000, 50000), (0, 0, 34000, 34000)):
            with self.subTest(rect=rect):
                widths, report = run([Shape('a', 'metal1', rect)])
                self.assertEqual(report['notices'], [WIDE])
                self.assertIn(('metal1', rect[2]), widths)

    def test_a_wide_stub_is_looked_up_but_its_length_is_not_a_notice(self):
        # The 2000 nm end face is no shorter than the 260 nm field range.
        widths, report = run([Shape('a', 'metal1', (0, 0, 37000, 2000))])
        self.assertIn(('metal1', 37000), widths)
        self.assertEqual(report['notices'], [])


class FeedAndBumpTests(unittest.TestCase):
    def test_a_plate_with_a_feed_wire_or_a_jog_still_reports_the_edge_width(self):
        for name, extra in (('feed', (40000, 24967, 45000, 25033)), ('jog', (40000, 24000, 40010, 26000))):
            with self.subTest(name=name):
                shapes = plate_with(extra)
                self.assertEqual(run(shapes)[1]['notices'], [WIDE])
                # The previous change measured each split span alone, so the long
                # sides lost their contiguous run (the top and bottom edges still
                # report the plate through the run-inside-range rule).
                items = grouped_geometry(shapes, ['metal1'], ())['metal1']
                side = next(e for e in capacitance.edges(items) if e.axis == 1 and e.coordinate == 0)
                field = field_range_nm(Coefficients().environment('metal1', 'substrate', 'open')[2].thickness)
                self.assertEqual({p.run for p in EDGE_PIECES(items, side, field) if p.width == 40000}, {50000})
                self.assertLess(min(p.run for p in merged_run_pieces(items, side, field) if p.width == 40000), 50000)

    def test_the_contiguous_run_ignores_deeper_pieces(self):
        jog = piece_list(plate_with((40000, 24000, 40010, 26000)), 'metal1', axis=1, coordinate=0)
        self.assertEqual([(p.low, p.high, p.width, p.run, p.skipped) for p in jog],
                         [(0, 24000, 40000, 50000, False), (24000, 26000, 40010, 2000, False),
                          (26000, 50000, 40000, 50000, False)])
        # A feed wire thinner than the plate is a bump too: it takes the plate's width.
        feed = piece_list(plate_with((40000, 24967, 45000, 25033)), 'metal1', axis=1, coordinate=0)
        self.assertEqual({(p.width, p.run, p.skipped) for p in feed}, {(40000, 50000, False)})

    def test_a_tapped_rail_keeps_its_back_edge(self):
        shapes = tapped_rail()
        provider, _, report = extract_all(shapes)
        self.assertEqual(report['notices'], [])
        self.assertEqual({width for _, width in provider.widths}, {65, 130})
        self.assertGreater(total(report), TAP_FLOOR)
        self.assertLess(total(report), 3.2e-16)
        with patch.object(capacitance, '_edge_pieces', merged_run_pieces):
            self.assertLess(total(run_report(shapes)), TAP_FLOOR)
        back = piece_list(shapes, 'metal1', axis=0, coordinate=0)
        self.assertEqual({(p.width, p.run, p.skipped) for p in back}, {(130, 5700, False)})

    def test_a_tee_crossbar_keeps_its_back_edge_at_the_crossbar_width(self):
        shapes = outline('T', 'metal1', 65, 3000)
        back = piece_list(shapes, 'metal1', axis=0, coordinate=0, normal=-1)
        self.assertEqual([(p.low, p.high, p.width, p.run, p.skipped) for p in back],
                         [(0, 3000, 65, 6000, False), (3000, 3065, 65, 6000, False),
                          (3065, 6000, 65, 6000, False)])
        with patch.object(capacitance, '_edge_pieces', merged_run_pieces):
            previous = total(run_report(shapes))
        self.assertGreater(total(run_report(shapes)), previous)

    def test_a_bump_between_unequal_flanks_is_judged_at_the_wider_flank(self):
        # Steps 65 / 130 / 300 / 200 / 65 deep: the 65 nm long bump is judged at its wider flank.
        rects = [(0, 0, 3000, 65), (3000, 0, 6000, 130), (6000, 0, 6065, 300), (6065, 0, 9000, 200),
                 (9000, 0, 12000, 65)]
        back = piece_list([Shape('a', 'metal1', r) for r in rects], 'metal1', axis=0, coordinate=0, normal=-1)
        self.assertEqual([(p.width, p.run, p.skipped) for p in back],
                         [(65, 12000, False), (130, 6000, False), (200, 3000, False), (200, 3000, False),
                          (65, 12000, False)])
        self.assertFalse(any(p.skipped for p in back))


def run_report(shapes):
    return run_with(shapes)[1]


def run_with(shapes):
    provider, _, report = extract_all(shapes)
    return provider, report


class FacingCornerTests(unittest.TestCase):
    def facing(self, kind, layer, w, n):
        shapes = outline(kind, layer, w, n)
        far = 2*n if kind == 'T' else n
        return shapes + [Shape('b', layer, (far+200, -5000, far+200+w, 5000))]

    def test_a_wire_facing_a_corner_never_pairs_with_its_length(self):
        for layer, w, lengths in CASES:
            for kind in ('L', 'T'):
                for n in (lengths[0], lengths[-1]):
                    with self.subTest(layer=layer, kind=kind, length=n):
                        provider, _, report = extract_all(self.facing(kind, layer, w, n))
                        self.assertEqual(report['notices'], [])
                        self.assertTrue(provider.pairs)
                        self.assertEqual(set(provider.pairs), {(layer, w, w)})
                        self.assertEqual({width for _, width in provider.widths}, {w})

    def test_without_the_facing_lookup_the_corner_is_paired_with_the_wire(self):
        # Negative control: without the facing-edge lookup the raw 37000 nm extent is paired.
        with patch.object(capacitance, '_facing_piece', lambda *args: None):
            provider, report = run_with(self.facing('L', 'metal1', 65, 37000))
        self.assertIn(('metal1', 65, 37000), provider.pairs)
        self.assertEqual(report['notices'], [NEIGHBOUR])

    def test_coupling_beside_a_skipped_face_is_mirror_symmetric(self):
        shapes = self.facing('L', 'metal1', 65, 37000)
        mirrored = [Shape(s.net, s.layer, (-s.rect[2], s.rect[1], -s.rect[0], s.rect[3])) for s in shapes]
        first = extract_all(shapes)[1]
        second = extract_all(mirrored)[1]
        self.assertEqual(first, second)
        # An ordinary facing pair still couples, and couples the same from either side.
        pair = [Shape('a', 'metal1', (0, 0, 65, 5000)), Shape('b', 'metal1', (265, 0, 330, 5000))]
        swapped = [Shape('b', 'metal1', pair[0].rect), Shape('a', 'metal1', pair[1].rect)]
        coupling = [row for row in extract_all(pair)[1] if {row['a'], row['b']} == {'a', 'b'}]
        self.assertEqual(len(coupling), 1)
        self.assertGreater(coupling[0]['farads'], 0)
        self.assertEqual(coupling, [row for row in extract_all(swapped)[1] if {row['a'], row['b']} == {'a', 'b'}])


RAILS = (((-30000, 38000, 70000, 41000), (0, 0, 40000, 38000)),
         ((-30000, 30000, 70000, 50000), (0, 0, 40000, 30000)))


def wide_layout(rng):
    """A pad wider than the verified range, optionally with a rail and stubs on its sides."""
    side = rng.randrange(33300, 42000)
    height = rng.randrange(side, 50000)
    shapes = [Shape('a', 'metal1', (0, 0, side, height))]
    if rng.random() < .7:
        thick = rng.choice((65, 130, 1000, 3000))
        reach = (rng.randrange(0, 40000), rng.randrange(0, 40000))
        shapes.append(Shape('a', 'metal1', (-reach[0], height, side+reach[1], height+thick)))
    if rng.random() < .5:
        stub = side+rng.choice((10, 500, 5000))
        shapes.append(Shape('a', 'metal1', (side, rng.randrange(0, height-65), stub, height)))
    return shapes


def narrow_layout(rng):
    kind = rng.choice(('straight', 'L', 'unequal L', 'T'))
    layer, w, lengths = rng.choice(CASES)
    length = rng.randrange(lengths[0], lengths[-1]+1)
    return layer, outline(kind, layer, w, length)


class EndFaceRangeTests(unittest.TestCase):
    def test_a_pad_on_a_rail_is_not_an_end_face_inside_the_range(self):
        for rail, pad in RAILS:
            with self.subTest(rail=rail):
                shapes = [Shape('a', 'metal1', rail), Shape('a', 'metal1', pad)]
                self.assertEqual(run(shapes)[1]['notices'], [WIDE])

    def test_a_seeded_sweep_has_no_silent_wide_layout_and_no_false_notice(self):
        rng = random.Random(20260616)
        silent = false = 0
        for _ in range(100):
            if run(wide_layout(rng))[1]['notices'] != [WIDE]:
                silent += 1
            layer, shapes = narrow_layout(rng)
            if run(shapes)[1]['notices']:
                false += 1
        self.assertEqual((silent, false), (0, 0))

    def test_a_one_nanometre_run_would_hide_the_rail_notice(self):
        # Negative control: an end face that always hides the notice loses the rail cases.
        rail, pad = RAILS[0]
        shapes = [Shape('a', 'metal1', rail), Shape('a', 'metal1', pad)]
        with patch.object(capacitance, '_edge_pieces', lambda items, edge, field: [
                capacitance._Piece(p.low, p.high, p.width, 1, p.skipped) for p in EDGE_PIECES(items, edge, field)]):
            self.assertEqual(run(shapes)[1]['notices'], [])


class BackEdgeCouplingTests(unittest.TestCase):
    def back_edge(self, kind, layer, w, n, nets=('a', 'b')):
        shapes = [Shape(nets[0], s.layer, s.rect) for s in outline(kind, layer, w, n)]
        far = 2*n if kind == 'T' else n
        return shapes + [Shape(nets[1], layer, (0, -200-w, far, -200))]

    def coupling(self, report):
        rows = [row for row in report['components'] if {row['a'], row['b']} == {'a', 'b'} and row['kind'] == 'lateral']
        self.assertEqual(len(rows), 1)
        return rows[0]['farads']

    def test_a_parallel_wire_couples_reciprocally_behind_an_l_or_a_t(self):
        for layer, w, lengths in CASES:
            for kind in ('L', 'T'):
                with self.subTest(layer=layer, kind=kind):
                    n = lengths[-1]
                    provider, report = run_with(self.back_edge(kind, layer, w, n))
                    self.assertEqual(report['notices'], [])
                    self.assertTrue(provider.pairs)
                    self.assertEqual(set(provider.pairs), {(layer, w, w)})
                    forward = self.coupling(report)
                    self.assertGreater(forward, 0)
                    swapped = run_with(self.back_edge(kind, layer, w, n, ('b', 'a')))[1]
                    self.assertEqual(self.coupling(swapped), forward)

    def test_the_raw_extent_would_pair_the_wire_with_the_crossbar_depth(self):
        # Negative control: without the judged facing width the wire meets the 37000 nm stem.
        with patch.object(capacitance, '_facing_piece', lambda *args: None):
            provider, _ = run_with(self.back_edge('T', 'metal1', 65, 37000))
        self.assertIn(('metal1', 65, 37000), provider.pairs)
