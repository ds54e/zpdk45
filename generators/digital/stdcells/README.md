<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Standard-cell generators

The installed library contains 53 predictive standard cells, including taps
and fillers.

`generate.py` defines cell topology and rectangle geometry. `architecture.py`
derives dimensions from the technology and checks the generated
`architecture.json` against them. `rail.py` derives rail width from the
technology LEF via rectangles. `gds.py` writes deterministic GDS without a
native dependency; `lef.py` derives ports and obstructions from actual metal
connectivity. `install.py` emits every cell in `ALL_NAMES` as `zpdk45_std`.
`verilog.py` derives the functional models from the topology truth tables
and Liberty state descriptions.

See [digital views](../README.md) for generation, checking and limits.

The installed cells share one generation path. The larger drive variants
reuse their unit-cell topology with scaled output stages. The scan flip-flop
adds a multiplexer at its master latch input.

## Wire a scan chain

Wire the chain yourself by instantiating two `SDFF_X1` flip-flops and
connecting the first cell's `Q` output (`Q0`) to the second cell's `SI` input.
Use the default functional Verilog model for the cells.

```verilog
module scan_chain (
    input CLK,
    input SE,
    input SI,
    input D0,
    input D1,
    output Q0,
    output Q1
);
    SDFF_X1 first  (.D(D0), .SI(SI), .SE(SE), .CLK(CLK), .Q(Q0));
    SDFF_X1 second (.D(D1), .SI(Q0), .SE(SE), .CLK(CLK), .Q(Q1));
endmodule
```

When `SE` is high, each cell takes its `SI` value just before the rising edge.
On the second edge, the second cell takes the bit the first cell stored on
the first edge. When `SE` is low, each cell takes its own `D` input on the
same rising edge. The outputs below are in first-cell, second-cell order.

| Mode | Inputs on rising edges of `CLK` | `(Q0, Q1)` after the last edge |
| --- | --- | --- |
| Serial shift | Keep `SE = 1`. Set `SI = 1` for the first edge and `SI = 0` for the second. | `(0, 1)` |
| Parallel capture | Set `SE = 0`, `D0 = 1` and `D1 = 0` for one edge. | `(1, 0)` |
