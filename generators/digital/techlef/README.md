<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Technology LEF generator

The technology LEF describes the predictive kit’s routing and cut layers.

`generate.py` emits LEF 5.8 directly from `tech/layers.json`, `rules.json`
and `stack.json`. It includes routing and cut layers, fixed vias, pitch,
wide-metal spacing, resistance and metal antenna ratios. Missing, invalid
or unrepresentable inputs fail before output is written. Routing direction
is a project convention, alternating from horizontal metal1.

See [digital views](../README.md) for generation, checking and limits.
