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
