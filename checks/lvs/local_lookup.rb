# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Exercise the generated index directly so both ambiguous and absent nets are
# testable independently of the connectivity graph's joins on the same layer.
owned = []
begin
  index = Zpdk45ShapeIndex.new(owned)
  rectangle = lambda do |left, bottom, right, top|
    RBA::Region.new(RBA::Box.new(left, bottom, right, top))
  end
  1024.times do |i|
    tile = rectangle.call(i * 10, 0, i * 10 + 8, 8)
    index.add_net(i, tile)
    tile._destroy
  end
  token = "AMBIGUOUS_TERMINAL_GEOMETRY"
  gap = rectangle.call(8, 0, 10, 4)
  raise "Edge contact counted as a net" unless index.net(gap, token).nil?
  begin
    index.net(gap, "RES_AMBIGUOUS_TERMINAL_GEOMETRY", true)
    raise "Accepted missing required terminal"
  rescue => error
    raise unless error.message == "RES_AMBIGUOUS_TERMINAL_GEOMETRY"
  ensure
    gap._destroy
  end
  both = rectangle.call(7, 1, 11, 3)
  begin
    index.net(both, token)
    raise "Missed terminal on two nets"
  rescue => error
    raise unless error.message == token
  ensure
    both._destroy
  end

  # Two pieces of one net still count once. Its empty centre also lies
  # inside the net's bounding box and must remain unconnected.
  ends = rectangle.call(0, 20, 4, 28)
  ends.insert(RBA::Box.new(8, 20, 12, 28))
  index.add_net(:ends, ends)
  across = rectangle.call(1, 22, 11, 24)
  raise "Split polygons counted as two nets" unless index.net(across, token) == :ends
  raise "Partial cover accepted" unless index.hits(across, true).empty?
  hole = rectangle.call(4, 21, 8, 27)
  ring = rectangle.call(0, 20, 12, 28)
  annulus = ring - hole
  index.add_net(:ring, annulus)
  raise "Polygon hole counted as a net" unless index.net(hole, token).nil?
  [ends, across, hole, ring, annulus].each { |part| part._destroy }

  # Count the exact intersections performed by the real lookup. With a
  # full scan, 1024 isolated terminals would take 1,048,576 intersections.
  intersections = 0
  1024.times do |i|
    physical = rectangle.call(i * 10 + 1, 2, i * 10 + 4, 6)
    probe = Object.new
    probe.define_singleton_method(:bbox) { physical.bbox }
    probe.define_singleton_method(:&) do |material|
      intersections += 1
      physical & material
    end
    raise "Wrong tile net" unless index.net(probe, token) == i
    physical._destroy
  end
  raise "Nonlocal terminal lookup" unless intersections == 1024
ensure
  owned.each { |shape| shape._destroy }
end
