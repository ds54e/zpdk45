# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixed project choices for the SRAM interfaces."""
from typing import NamedTuple


class Member(NamedTuple):
    master: str
    words: int
    bits_per_word: int
    library: str
    output_load_ff: int


# The new output loads are design targets per DOUT bit.
FAMILY = (
    Member('ZPDK45_SRAM_4X2', 4, 2, 'libs.ref/zpdk45_sram/', 4),
    Member('ZPDK45_SRAM_8X2', 8, 2, 'libs.ref/zpdk45_sram_8x2/', 4),
    Member('ZPDK45_SRAM_8X4', 8, 4, 'libs.ref/zpdk45_sram_8x4/', 4),
)
