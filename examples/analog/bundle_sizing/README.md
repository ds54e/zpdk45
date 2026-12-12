<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# OTA sizing replay

Three five-transistor OTA sizings that you can re-simulate without a source
checkout. You need the installed kit, Python 3.12 or later and ngspice 44.2.
Copy this folder anywhere and name the installed kit with `--pdk`; it may have
any directory name. The Python helper comes from that kit, also when the folder
sits under `examples/analog/`:

```sh
TOOLS_PREFIX=/path/to/tools python3 bundle_sizing/replay.py --pdk build/pdk
```

Each line shows a verdict, the missed targets and the measurements:

| Case | Verdict | What it shows |
| --- | --- | --- |
| `nominal` | PASS | The sizing for a 0.7 V input common mode meets the targets. |
| `fault` | FAIL | The same sizing at 0.6 V leaves too little voltage across the tail transistor. |
| `repaired` | PASS | A new sizing for 0.6 V meets the same targets. |

The command exits 0 when all three verdicts and recorded measurements
reproduce, 1 when one does not, and 2 when it cannot run, for example when a
file differs from `manifest.json` or `--pdk` does not name a usable kit.

The targets are project values: open-loop gain at least 34 dB, unity-gain
frequency at least 50 MHz, phase margin at least 60 degrees and every
transistor at least 20 mV above its saturation voltage. The conditions are
1.0 V supply, 1 pF load, `tt` corner and 27 °C. The bias current is an ideal
source. The netlists have no layout parasitics and no drain or source junction
area. The models are predictive, with no silicon comparison.

The replay checks recorded sizings. It does not run the sizing engine.
`capabilities.json` lists the requests that the design tables and sizing
engine refuse. Flicker noise is one of them.
