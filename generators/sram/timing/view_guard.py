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
_POWER_HEADER = f'/* {POWER_MARKER}:'
_MARKED = (rf'{POWER_MARKER}|\b{POWER_ATTRIBUTE}\s*:\s*(?:"\s*power_only\s*"|power_only)\s*;|'
           rf'library\s*\(\s*"?[A-Za-z0-9_]+{POWER_NAME_SUFFIX}"?\s*\)')
_JOIN = r'\\\r?\n'
_OPEN = rf'"|/(?:{_JOIN})*[*/]|{_JOIN}'
_QUOTED_END = r'(?:\\(?:\r\n|.)|[^"\\])*(?:"|\\?$)'
_QUOTED = rf'"{_QUOTED_END}'
_LINE_END = r'[\r\n]|$'
_STATE = r'\s*"?\s*([^"\s(),]+)\s*"?\s*'
_STUB = (
    rf'\b(?:ff|ff_bank|latch)\s*\({_STATE},{_STATE}(?:,\s*[0-9]+\s*)?\)\s*\{{(?:{_QUOTED}|[^"{{}}])*?'
    r'\b(?:next_state|data_in)\s*:\s*"?\s*(?:\(\s*)*'
    r'(?:\1|!\s*(?:\(\s*)*\2)\s*(?:\)\s*)*"?\s*(?:;|\})'
)
_PROBE = rf'{_MARKED}|{_STUB}|{_QUOTED}'


def refuse_power_only(text):
    """Raise before loading a marked view or a stripped, self-holding view."""
    code = []
    opener = re.compile(_OPEN)
    quoted_end = re.compile(_QUOTED_END, re.DOTALL)
    line_end = re.compile(_LINE_END)
    # Scan code for entry into a string or comment, then advance to its end.
    lead, end = True, 0
    while token := opener.search(text, end):
        gap = text[end:token.start()]
        code.append(gap)
        lead = lead and not gap.strip()
        end = token.end()
        if token[0] == '"':
            end = quoted_end.match(text, end).end()
            code.append(text[token.start():end])
            lead = False
        elif token[0].startswith('/'):
            if lead and text.startswith(_POWER_HEADER, token.start()):
                raise ValueError(REFUSAL)
            if token[0].endswith('*'):
                close = text.find('*/', end)
                end = len(text) if close < 0 else close + 2
            else:
                end = line_end.search(text, end).start()
            # Keep tokens on either side of a comment from joining.
            code.append(' ')
    code.append(text[end:])
    if any(not match[0].startswith('"') for match in re.finditer(_PROBE, ''.join(code), re.DOTALL)):
        raise ValueError(REFUSAL)


def guard_file(path):
    """Inspect the actual Liberty bytes before creating a native load command."""
    try:
        refuse_power_only(Path(path).read_bytes().decode('ascii'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'{Path(path).name}: {exc}') from exc


def tcl_check():
    """Inspect relocatable installed files before native tools load them."""
    # Tcl uses \m for a word start. Braces in the pattern are balanced
    # or escaped so they can be carried literally in a Tcl braced word.
    probe = _PROBE.replace(r'\b', r'\m')
    refuse = f'error "$path: {REFUSAL}"'
    return [
        '  set input [open $path rb]',
        '  try { set text [read $input] } finally { close $input }',
        '  set code ""; set lead 1; set end 0',
        f'  while {{[regexp -indices -start $end {{{_OPEN}}} $text token]}} {{',
        '    lassign $token start last',
        '    set gap [string range $text $end [expr {$start - 1}]]',
        '    append code $gap',
        '    set lead [expr {$lead && [string trim $gap] eq ""}]',
        '    set end [expr {$last + 1}]',
        '    set open [string range $text $start $last]',
        r'    if {$open eq "\""} {',
        f'      regexp -indices -start $end {{{_QUOTED_END}}} $text quoted',
        '      set last [lindex $quoted 1]',
        '      set end [expr {$last + 1}]',
        '      append code [string range $text $start $last]',
        '      set lead 0',
        '    } elseif {[string index $open 0] eq "/"} {',
        '      if {$lead && '
        f'[string range $text $start [expr {{$start + {len(_POWER_HEADER) - 1}}}]] eq {{{_POWER_HEADER}}}}} {{',
        f'        {refuse}',
        '      }',
        '      if {[string index $open end] eq "*"} {',
        '        set close [string first "*/" $text $end]',
        '        set end [expr {$close < 0 ? [string length $text] : $close + 2}]',
        '      } else {',
        f'        regexp -indices -start $end {{{_LINE_END}}} $text newline',
        '        set end [lindex $newline 0]',
        '      }',
        '      append code " "',
        '    }',
        '  }',
        '  append code [string range $text $end end]',
        f'  foreach {{match state complement}} [regexp -all -inline {{{probe}}} $code] {{',
        rf'    if {{[string index $match 0] ne "\""}} {{ {refuse} }}',
        '  }',
    ]
