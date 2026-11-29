<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Transistor model targets

[nMOS](nmos.json) and [pMOS](pmos.json) list the standard-threshold fitting
targets and the room-temperature mismatch targets. Each entry gives the
quantity, value, unit, measurement conditions, tolerance, source class and
any source records.
The four shared gate-stack entries appear in both files.

- `ROADMAP` values come from published roadmaps. The class specifies when a
  value is scaled, interpolated or derived.
- `TEXTBOOK` values or relations come from an admitted textbook.
- `PREPRINT` entries come from a public preprint. A qualitative entry records
  a trend.
- `PEER_REVIEWED` entries record published measurements.
- `PROJECT_VALUE` entries are project choices or follow from elementary
  relations for the chosen device: general-purpose bulk planar CMOS with a
  poly-Si/SiON gate stack, a 1.0 V supply and a 50 nm drawn short gate.
  Where a roadmap brackets or bounds the choice, it supplies a cross-check.

The target specification, which is outside the public tree, records that
no compact-model card or parameter listing was opened when these values
were chosen. It says that only comparisons of physical targets with the
quantities achieved came from the pilot fit. The pilot's report is also
outside the public tree. The records do not say whether the pilot was the
earlier fixed-input fit or another trial, or whether it moved any target
and in which direction.

Of the 72 standard-threshold target rows, 35 list a source and 37 list no
source. Of the 37 rows without a source, 35 are project values. The other
two, `P-L-11` and
`P-P-02`, keep their preprint and roadmap classifications in the frozen
data, but no record in the tree supports either value for the pMOS device.
Read both as project values. The labels will change when the targets are
next fitted.
Some project values cite sources as cross-checks or for a derivation.

## High-threshold target inventory

The high-threshold pair is qualified at the typical corner, 27 °C and 1.0 V.
The threshold magnitude target is 95 mV above the corresponding
standard-threshold target at 50 nm and 1 µm drawn length. All nominal and
paired rows are project values. Paired rows compare the two threshold
options under the same conditions. Deferred rows identify measurements
outside nominal qualification.

| Device | Nominal rows | Paired rows | Deferred rows |
| --- | ---: | ---: | ---: |
| [High-threshold nMOS](hvt/nmos.json) | 23 | 8 | 13 |
| [High-threshold pMOS](hvt/pmos.json) | 23 | 8 | 13 |
| Total | 46 | 16 | 26 |

## Thick-oxide target inventory

Release 1.2 includes 13 thick-oxide target rows per polarity. The preprint
comparisons check curve shapes from a different process.

| Device | Fitted project values | Fixed project values | Roadmap entries | Project checks | Shape comparisons with a preprint |
| --- | ---: | ---: | ---: | ---: | ---: |
| Thick-oxide nMOS | 4 | 1 | 3 | 3 | 2 |
| Thick-oxide pMOS | 4 | 1 | 3 | 3 | 2 |
| Total | 8 | 2 | 6 | 6 | 4 |

## Reasons for project values

The tables cover the 37 entries labelled exactly `PROJECT_VALUE`. Four more
entries carry a qualified project-value label. The short-device off-current
targets follow the chosen general-purpose device and fall between the 2005
roadmap's low-operating-power and high-performance entries. The typical gate
leakage densities are project judgements for 1.5 nm SiON, with the pMOS value
lower because hole tunnelling is weaker. Their ceiling comes from the 2005
roadmap leakage relation. [2005 roadmap](../../sources/itrs-2005-pids.json)

The fT estimates use gm = κ·Ion/(VDD − Vt) at the supply voltage, with κ
the local drive-current exponent. For the short devices, Vt is the
strong-inversion threshold and the specification treats the supply-point
estimates as lower bounds on the peak. For the long devices it estimates
the peak at the top of the gate-voltage sweep.

For `N-L-05`, `P-L-05`, `N-P-03` through `N-P-05` and `P-P-03` through
`P-P-05`, the specification names only the physical situation and records
no derivation of the value.

### nMOS

| Row | Reason |
| --- | --- |
| N-S-01 | Add DIBL times the 0.95 V drain-bias difference to the saturation threshold. |
| N-S-02 | Choose a saturation threshold consistent with off-current and subthreshold swing. The 100-fold drop from threshold current to off-current at 95 mV/dec gives a lower bound of about 0.19 V. As a cross-check, the 2005 roadmap's low-operating-power entry shifts from 0.288 V at 3 nA/µm to about 0.21 V at 20 nA/µm. The roadmap uses a calculated threshold, while the target uses constant-current extraction. [2005 roadmap, Table 41c and note 7](../../sources/itrs-2005-pids.json) |
| N-S-05 | Project judgement for halo-implanted bulk CMOS with a physical gate length of about 40–45 nm and 1.5 nm equivalent oxide thickness. Constant-current extraction in moderate inversion contributes several mV/V even at long lengths. The 2007 roadmap's value above 340 mV/V is for a 25 nm high-performance gate and is outside this device's scope. [2007 roadmap, note 7](../../sources/itrs-2007-pids.json) |
| N-S-06 | Add 10–20 mV/dec of short-channel degradation to the long-channel swing. |
| N-S-07 | Charge sharing makes the temperature slope smaller in magnitude than for the long device. |
| N-S-08 | Estimate fT as gm/(2π Cgg). At the supply voltage, the drive-current slope uses a power-law exponent of 1.2–1.4. The capacitance includes ⅔ to 0.85 of the channel inversion capacitance and overlap/fringe at both edges, with the drain AC-grounded. These estimates give about 214–469 GHz before rounding outward. [Textbook, sections 6.9–6.10](../../sources/hu-msdic-ch6.json) |
| N-L-01 | Keep the long-channel linear threshold near the short-channel linear threshold because the halo implants give reverse short-channel behaviour. |
| N-L-02 | Bound the drop from linear to saturation threshold using the long-channel DIBL limit in N-L-05. |
| N-L-03 | Estimate the saturation current with the square-law relation including a bulk-charge factor of about 1.2, universal electron mobility at a 1 V gate bias and series resistance. Velocity saturation is negligible at this length. [Textbook, equations 6.3.7 and 6.9.12b](../../sources/hu-msdic-ch6.json) |
| N-L-04 | The exponential subthreshold relation gives about 4 pA/µm of channel leakage from a 0.35 V threshold and 80 mV/dec swing. The target bounds leakage at the source terminal. A separate physical check bounds the drain-terminal excess. |
| N-L-05 | Bound DIBL for a long device. The constant-current extraction alone contributes several mV/V. |
| N-L-06 | Multiply the thermal slope of 59.6 mV/dec at 27 °C by a subthreshold factor of about 1.3–1.4 for a heavily doped channel. |
| N-L-08 | Choose the temperature exponent for phonon-limited inversion mobility. The textbook gives an approximate T⁻³⁄² dependence for surface mobility. [Textbook, page 203](../../sources/hu-msdic-ch6.json) |
| N-L-09 | Estimate the temperature derivative of the Fermi potential for a channel doping of about 10¹⁸ cm⁻³. |
| N-L-12 | Estimate fT as gm/(2π Cgg). Estimate gm from the long-channel drive-current band with a local exponent of 1.5–1.8 to account for mobility degradation. Use ⅔ of the channel inversion capacitance plus overlap/fringe at both edges, since velocity saturation is negligible. This gives about 1.36–3.32 GHz before rounding outward. [Textbook, equation 6.3.7](../../sources/hu-msdic-ch6.json) |
| N-P-03 | Choose the zero-bias area capacitance for an n+ junction against a p-well at about 10¹⁸ cm⁻³. |
| N-P-04 | Base the isolation sidewall capacitance on the sidewall over the junction depth. |
| N-P-05 | Base the gate-edge sidewall capacitance on the junction against the halo region. |

### pMOS

| Row | Reason |
| --- | --- |
| P-S-01 | Add DIBL times the 0.95 V drain-bias difference to the magnitude of the saturation threshold. |
| P-S-02 | Use the off-current and subthreshold-swing reasoning in N-S-02. The 2005 roadmap applies the same leakage scenario to pMOS. [2005 roadmap, Table 41c and notes 7–8](../../sources/itrs-2005-pids.json) |
| P-S-05 | Project judgement. There is no reason recorded for the chosen value. |
| P-S-06 | Use the same short-channel swing degradation as N-S-06. |
| P-S-07 | Use the charge-sharing reasoning in N-S-07. |
| P-S-08 | Use the short-channel capacitance estimate in N-S-08 with the pMOS drive-current slope. Use a power-law exponent of 1.2–1.5 because holes are less velocity-saturated. This gives about 96–226 GHz before rounding outward. [Textbook, sections 6.9–6.10](../../sources/hu-msdic-ch6.json) |
| P-S-09 | Choose the nMOS source-plus-drain resistance by symmetry. The 2005 roadmap gives the nMOS maximum, and none of the sources read gives a pMOS value. [2005 roadmap, Table 41c and note 12](../../sources/itrs-2005-pids.json) |
| P-L-01 | Use the reverse short-channel reasoning in N-L-01 for the threshold magnitude. |
| P-L-02 | Bound the drop from linear to saturation threshold magnitude using the long-channel DIBL limit in P-L-05. |
| P-L-03 | Use the long-channel saturation-current estimate in N-L-03 with universal hole mobility at a 1 V gate-bias magnitude. The specification warns that its hole mobilities may be about 10% high. [Textbook, equations 6.3.8 and 6.9.12b](../../sources/hu-msdic-ch6.json) |
| P-L-04 | Use the channel-leakage estimate in N-L-04 for the source-terminal current magnitude. |
| P-L-05 | Bound DIBL for a long device. |
| P-L-06 | Use the thermal slope and subthreshold factor in N-L-06. |
| P-L-08 | Project judgement. There is no reason recorded for the chosen value. |
| P-L-09 | Use the Fermi-potential temperature dependence in N-L-09 for the slope of the threshold magnitude. |
| P-L-12 | Use the long-channel capacitance estimate in N-L-12 with gm from the pMOS drive-current band and a local exponent of 1.6–1.9. This gives about 0.51–1.47 GHz before rounding outward. [Textbook, equation 6.3.7](../../sources/hu-msdic-ch6.json) |
| P-P-03 | Choose the zero-bias area capacitance for a p+ junction against an n-well. |
| P-P-04 | Use the sidewall-over-junction-depth reasoning in N-P-04. |
| P-P-05 | Use the gate-edge halo-region reasoning in N-P-05. |
