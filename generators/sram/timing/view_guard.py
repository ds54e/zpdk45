# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep SRAM analysis-only power views out of timing and synthesis."""
from pathlib import Path
import re


POWER_MARKER = 'ZPDK45_SRAM_POWER_ONLY'
POWER_ATTRIBUTE = 'zpdk45_view'
POWER_NAME_SUFFIX = '__power_only'
REFUSAL = 'SRAM power-only Liberty cannot be used for timing or synthesis'

# These patterns also run in the installed Tcl loader. The state-group probe
# is independent of the file's name, header, and library attributes.
_MARKED = (rf'{POWER_MARKER}|{POWER_ATTRIBUTE}\s*:\s*"?power_only"?\s*;|'
           rf'library\s*\(\s*"?[A-Za-z0-9_]+{POWER_NAME_SUFFIX}"?\s*\)')
_NON_CODE = r'("(?:\\.|[^"\\])*")|/\*[^*]*\*+(?:[^/*][^*]*\*+)*/|//[^\r\n]*|\\\r?\n'
_STUB = (
    r'\b(?:ff|latch)\s*\(\s*"?([^"\s(),]+)"?\s*,\s*"?[^"\s(),]+"?\s*\)\s*\{[^{}]*?'
    r'\b(?:next_state|data_in)\s*:\s*(?:"\s*\1\s*"|\1)\s*(?:;|\})'
)


def refuse_power_only(text):
    """Raise before loading a marked view or a stripped, self-holding view."""
    if re.search(_MARKED, text) or re.search(_STUB, re.sub(_NON_CODE, r'\1 ', text, flags=re.DOTALL)):
        raise ValueError(REFUSAL)


def guard_file(path):
    """Inspect the actual Liberty bytes before creating a native load command."""
    try:
        refuse_power_only(Path(path).read_text(encoding='ascii'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'{Path(path).name}: {exc}') from exc


def tcl_check():
    """Inspect relocatable installed files before native tools load them."""
    # Tcl uses \m for a word start. Braces in the pattern are balanced
    # or escaped so they can be carried literally in a Tcl braced word.
    stub = _STUB.replace(r'\b', r'\m')
    return [
        '  set input [open $path r]',
        '  try { set text [read $input] } finally { close $input }',
        f'  if {{[regexp {{{_MARKED}}} $text] || '
        rf'[regexp {{{stub}}} [regsub -all {{{_NON_CODE}}} $text {{\1 }}]]}} {{',
        f'    error "$path: {REFUSAL}"',
        '  }',
    ]
