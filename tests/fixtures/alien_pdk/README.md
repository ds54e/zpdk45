<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Synthetic files of a fictional process

These files test that the `zprobe` command does not depend on the names of
ZPDK45. Every file here was written by hand for this repository. No file, value
or name was taken from another process design kit. The numbers are invented:
they do not describe any real process and must not be used for design.

| Item | Names used |
| --- | --- |
| Supply and body rails | `VPWR`, `VGND`, `VPB`, `VNB` |
| Library | `alien_std_tt_1p1v_25c` |
| Cells | `ALN_INV_X1`, `ALN_BUF_X2`, `ALN_DFF_X1` |
| Devices | `aln_nfet_rvt`, `aln_pfet_rvt` |
| GDS layers | active 110/0, gate 111/0, M_BOT 120/0, M_TOP 121/0 (1 nm unit) |
| Pair cells | `ALN_PAIR_A0`, `ALN_PAIR_A1`, `ALN_PAIR_B0`, `ALN_PAIR_B1` |
| Nets and clock | `u_aln_0/y`, `clk_alien` (SPEF divider `/`, delimiter `\|`) |

The test writes the GDS layouts itself, so no binary file is stored here.

| File | Use |
| --- | --- |
| `alien_std.lib` | Liberty with delay and transition sigma tables |
| `alien_nosigma.lib` | The same library without sigma tables |
| `alien_negsigma.lib` | The same library with negative sigma values |
| `alien_top.v`, `alien_top.sdc` | Netlist and constraints of `alien_top` |
| `alien_top_coupled.spef` | Parasitics with coupling between two nets |
| `alien_top_uncoupled.spef` | Parasitics without coupling |
| `alien_roles.json` | Layer roles for `zprobe match-audit` |
| `alien_lut.json`, `alien_ms.json` | Inputs that `lut-size` and `ms-check` must refuse |
