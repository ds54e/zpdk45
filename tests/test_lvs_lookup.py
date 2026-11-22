# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast checks of the actual lookup statements emitted in the application deck."""
import unittest

from generators.klayout import lvs


class LocalLookupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.deck = lvs.render_api(lvs.load_tech())

    def method(self, signature):
        return self.deck.split('  def ' + signature + '\n', 1)[1].split('\n  end\n', 1)[0]

    def test_two_distinct_nets_raise_and_an_empty_optional_terminal_returns_nil(self):
        hits = self.method('hits(probe, cover = false)')
        self.assertIn('ordinal = shape.property(1)', hits)
        self.assertIn('(candidates[ordinal] ||= RBA::Region.new).insert(shape.polygon)', hits)
        self.assertIn('candidates.filter_map do |ordinal, material|', hits)
        self.assertIn('part = cover ? probe - material : probe & material', hits)
        self.assertIn('ordinal if (cover ? part.is_empty? : !part.is_empty?)', hits)
        resolve = self.method('net(probe, token, required = false)').strip().splitlines()
        self.assertEqual([line.strip() for line in resolve], [
            'ordinals = hits(probe)',
            'raise token if ordinals.size > 1 || (required && ordinals.empty?)',
            '@tags.fetch(ordinals.first) unless ordinals.empty?',
        ])
        self.assertIn('net_indexes[material].net(shape, "AMBIGUOUS_TERMINAL_GEOMETRY")', self.deck)

    def test_only_index_construction_enumerates_nets(self):
        build = self.method('self.nets(owner, circuit, material, owned)')
        self.assertEqual(build.count('circuit.each_net'), 1)
        self.assertIn('shapes._destroy', build)
        hits = self.method('hits(probe, cover = false)')
        self.assertIn('@shapes.each_overlapping(probe.bbox) do |shape|', hits)
        self.assertNotIn('@shapes.each ', hits)
        self.assertNotIn('@tags.each', hits)
        self.assertNotIn('circuit.each_net', hits)
        local = self.method('local(box, temporary)')
        self.assertIn('@shapes.each_overlapping(box)', local)
        self.assertNotIn('@shapes.each ', local)
        mos = self.deck.split('def zpdk45_mos_extract(', 1)[1].split('\ndef zpdk45_res_extract', 1)[0]
        self.assertNotIn('each_net', mos)
        self.assertNotIn('shapes_of_net', mos)
        self.assertIn('island_hits = islands.hits(region, true)', mos)
        self.assertIn('local_sd = sd_index.local(box.enlarged(1), temporary)', mos)

    def test_passive_terminal_queries_reuse_the_index(self):
        for runtime, query in [
            (lvs.RES_RUNTIME, 'net_index.net(probes[side], "RES_AMBIGUOUS_TERMINAL_GEOMETRY", true)'),
            (lvs.DIO_RUNTIME, 'net_indexes[material].net(shape, "DIO_AMBIGUOUS_TERMINAL_GEOMETRY")'),
            (lvs.MOM_RUNTIME, 'net_indexes[name].net(probe, "MOM_BUS_CONNECTION", true)'),
        ]:
            with self.subTest(query=query):
                self.assertIn(query, runtime)
                self.assertNotIn('each_net', runtime)
                self.assertNotIn('shapes_of_net', runtime)

    def test_slanted_materials_keep_the_drawn_region_and_nets_are_copied_as_returned(self):
        material = self.method('self.material(region, owned)')
        self.assertIn('region.each.any? { |polygon| !polygon.is_rectilinear? }', material)
        self.assertIn('index.use_source(region)\n    else\n      region.each_merged', material)
        self.assertIn('return @source if @source', self.method('local(box, temporary)'))
        nets = self.method('add_net(net, shapes)')
        self.assertIn('shapes.each { |polygon| insert(polygon, ordinal) }', nets)
        self.assertNotIn('each_merged', nets)
