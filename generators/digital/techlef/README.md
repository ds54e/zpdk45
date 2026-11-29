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

## Write a standalone technology LEF

From the checkout root, run this command with the kit’s Python:

```sh
python -m generators.digital.techlef.generate --output build/views/routing.lef
```

Change `--output` to choose where the single technology LEF file is written.

See [digital views](../README.md) for how to build the installed kit, check
the views and find their limits.
