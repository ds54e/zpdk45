# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Emit and verify a binary-weighted SAR controller."""
from hashlib import sha256
import os
import re
import stat

from tools.strict_io import _open_directory, atomic_write_file, private_parent, require_int, safe_path

MODULE = 'zpdk45_sar10_ctrl'
KEYWORDS = set("""
always and assign automatic begin buf bufif0 bufif1 case casex casez cell cmos config deassign default defparam design
disable edge else end endcase endconfig endfunction endgenerate endmodule endprimitive endspecify endtable endtask
event for force forever fork function generate genvar highz0 highz1 if ifnone incdir include initial inout input
instance integer join large liblist library localparam macromodule medium module nand negedge nmos nor noshowcancelled
not notif0 notif1 or output parameter pmos posedge primitive pull0 pull1 pulldown pullup pulsestyle_onevent
pulsestyle_ondetect rcmos real realtime reg release repeat rnmos rpmos rtran rtranif0 rtranif1 scalared showcancelled
signed small specify specparam strong0 strong1 supply0 supply1 table task time tran tranif0 tranif1 tri tri0 tri1
triand trior trireg unsigned use vectored wait wand weak0 weak1 while wire wor xnor xor
""".split())
SV_KEYWORDS = set("""
accept_on alias always_comb always_ff always_latch assert assume before bind bins binsof bit break byte chandle
checker class clocking const constraint context continue cover covergroup coverpoint cross dist do endchecker endclass
endclocking endgroup endinterface endpackage endprogram endproperty endsequence enum eventually expect export extends
extern final first_match foreach forkjoin global iff ignore_bins illegal_bins implements implies import inside int
interconnect interface intersect join_any join_none let local logic longint matches modport nettype new nexttime null
package packed priority program property protected pure rand randc randcase randsequence ref reject_on restrict return
s_always s_eventually s_nexttime s_until s_until_with sequence shortint shortreal soft solve static string strong
struct super sync_accept_on sync_reject_on tagged this throughout timeprecision timeunit type typedef union unique
unique0 until until_with untyped uwire var virtual void wait_order weak wildcard with within
""".split())
BANNED = SV_KEYWORDS | set("""# $ deassign force forever initial real realtime release time tri tri0 tri1
triand trior trireg wait wand wor""".split())
DRIVES = ('trial_code = code | trial_mask', 'hi = state == TRIAL ? trial_code : code', 'lo = ~hi')

def _validate(module_name, bits):
    require_int(bits, 'bits', minimum=4, maximum=12)
    if (type(module_name) is not str or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', module_name)
            or module_name in KEYWORDS | SV_KEYWORDS):
        raise ValueError('Expected a Verilog module identifier')

def emit_sar_ctrl_verilog(*, module_name=MODULE, bits=10) -> str:
    """Return fixed-width Verilog-2001 with synchronous active-low reset."""
    _validate(module_name, bits)
    return f"""module {module_name} (
    input wire clk,
    input wire rst_n,
    input wire start,
    input wire cmp_out,
    output reg track,
    output reg eval,
    output reg done,
    output reg [{bits - 1}:0] code,
    output wire [{bits - 1}:0] hi,
    output wire [{bits - 1}:0] lo
);
    localparam [1:0] IDLE = 2'd0, SAMPLE = 2'd1, TRIAL = 2'd2, DONE = 2'd3;
    reg [1:0] state;
    reg [{bits - 1}:0] trial_mask;
    wire [{bits - 1}:0] trial_code;

    assign trial_code = code | trial_mask;
    assign hi = state == TRIAL ? trial_code : code;
    assign lo = ~hi;

    always @* begin
        track = state == SAMPLE;
        eval = state == TRIAL;
        done = state == DONE;
    end

    always @(posedge clk) begin
        if (!rst_n) begin
            state <= IDLE;
            code <= {bits}'d0;
            trial_mask <= {bits}'d0;
        end else begin
            case (state)
                IDLE, DONE: if (start) begin
                    state <= SAMPLE;
                    code <= {bits}'d0;
                    trial_mask <= {bits}'d{1 << (bits - 1)};
                end
                SAMPLE: state <= TRIAL;
                TRIAL: begin
                    if (cmp_out)
                        code <= trial_code;
                    trial_mask <= trial_mask >> 1;
                    if (trial_mask == {bits}'d1)
                        state <= DONE;
                end
            endcase
        end
    end
endmodule
"""

def write_sar_ctrl_verilog(path, *, module_name=MODULE, bits=10) -> str:
    """Write the controller in a private directory and return its text."""
    source = emit_sar_ctrl_verilog(module_name=module_name, bits=bits)
    out = safe_path(path, allow_missing=True)
    with _open_directory(out.parent) as parent:
        private_parent(parent)
        if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700: raise ValueError('RTL parent must be mode 0700')
        atomic_write_file(out, source.encode('utf-8'))
    return source

def _tokens(source):
    uncommented = re.sub(r'//[^\n]*|/\*[\s\S]*?\*/', ' ', source)
    return re.findall(r"[A-Za-z_][A-Za-z0-9_$]*|[0-9]+'[bd][0-9]+|[0-9]+|===|!==|==|!=|<=|>=|<<|>>|[^ \t\r\n]",
                      uncommented)

def lint_synthesizable_verilog(source: str, *, module_name=MODULE, bits=10) -> dict:
    """Check the controller's structure, independently of the emitter, and digest the checked source.

    This is a static check of ports, constructs, clocked assignments and the
    differential drive. It does not prove that the state machine behaves.
    """
    _validate(module_name, bits)
    if re.search(r'["`\\]|synopsys|pragma|translate_(?:off|on)|synthesis[\s_]*(?:off|on)', source, re.I):
        raise ValueError('Compiler directives, strings, escapes and synthesis pragmas are not allowed')
    tokens = _tokens(source)
    if BANNED & set(tokens): raise ValueError(f'Unsupported Verilog construct: {sorted(BANNED & set(tokens))}')
    if (tokens[:3] != ['module', module_name, '('] or tokens[-1] != 'endmodule'
            or tokens.count('module') != 1 or tokens.count('endmodule') != 1):
        raise ValueError('Expected exactly one module with the requested name')
    vector = f'[{bits - 1}:0]'
    ports = ('input wire clk, input wire rst_n, input wire start, input wire cmp_out, output reg track, '
             f'output reg eval, output reg done, output reg {vector} code, output wire {vector} hi, '
             f'output wire {vector} lo)')
    if tokens[3:tokens.index(';')] != _tokens(ports):
        raise ValueError('Port declarations differ from the controller interface')
    clocked, depth, inside = [], 0, False
    for index, token in enumerate(tokens):
        # A clocked block ends at the next module item outside every begin and case.
        if depth == 0 and token in {'always', 'assign', 'wire', 'reg', 'localparam', 'endmodule'}:
            inside = False
        if (token == 'always') != (tokens[index + 1:index + 2] == ['@']):
            raise ValueError('Expected event controls only directly after always')
        if token == 'always' and tokens[index + 2] == '(':
            event = tokens[index + 3:tokens.index(')', index)]
            inside = bool({'posedge', 'negedge'} & set(event))
            clocked += [event] if inside else []
        if inside:
            depth += (token in {'begin', 'case', 'casez', 'casex'}) - (token in {'end', 'endcase'})
            if token == '=': raise ValueError('Blocking assignment in a clocked block')
    if clocked != [['posedge', 'clk']]: raise ValueError('Expected one clocked block on posedge clk')
    drives = [tokens[i + 1:tokens.index(';', i)] for i, token in enumerate(tokens) if token == 'assign']
    if sorted(drives) != sorted(map(_tokens, DRIVES)) or (tokens.count('hi'), tokens.count('lo')) != (3, 2):
        raise ValueError('Expected the complementary hi and lo drive of the trial code')
    return dict(passed=True, sha256=sha256(source.encode('utf-8')).hexdigest())

def simulate_sar_conversion(target_code: int, *, bits=10, hold_cycles=3, reset_at_cycle=None) -> dict:
    """Sample outputs after each rising edge, with reset IDLE at trace index zero.

    Start is pulsed at index one. An optional reset at a later trace index
    aborts the conversion or clears DONE, and the remaining clocks keep IDLE.
    """
    require_int(bits, 'bits', minimum=4, maximum=12)
    full_scale = (1 << bits) - 1
    require_int(target_code, 'target_code', minimum=0, maximum=full_scale)
    require_int(hold_cycles, 'hold_cycles', minimum=0)
    latency = bits + 2
    if reset_at_cycle is not None:
        require_int(reset_at_cycle, 'reset_at_cycle', minimum=1, maximum=latency + hold_cycles)
    trace = []
    for cycle in range(latency + hold_cycles + 1):
        if cycle == 0 or cycle == reset_at_cycle: state, code, trial_mask = 'IDLE', 0, 0
        elif cycle == 1: state, code, trial_mask = 'SAMPLE', 0, 1 << (bits - 1)
        elif state == 'SAMPLE': state = 'TRIAL'
        elif state == 'TRIAL':
            if target_code >= (code | trial_mask): code |= trial_mask
            trial_mask >>= 1
            if not trial_mask: state = 'DONE'
        hi = code | trial_mask if state == 'TRIAL' else code
        lo = full_scale ^ hi
        if hi ^ lo != full_scale or hi & lo:
            raise AssertionError('Differential bottom-plate drive is not complementary')
        trace.append((state, state == 'SAMPLE', state == 'TRIAL', state == 'DONE', hi, lo))
    cycle_count = latency if reset_at_cycle is None else min(reset_at_cycle, latency)
    return dict(code=code, done=state == 'DONE', cycle_count=cycle_count, trace=trace)

def verify_all_codes(*, bits=10) -> dict:
    """Verify every code of the Python model and each halving of its candidate interval."""
    require_int(bits, 'bits', minimum=4, maximum=12)
    count = 1 << bits
    for target in range(count):
        result = simulate_sar_conversion(target, bits=bits, hold_cycles=0)
        if not result['done'] or result['code'] != target or result['cycle_count'] != bits + 2:
            raise AssertionError(f'Incorrect SAR result for code {target}')
        trials = [hi for state, _, _, _, hi, _ in result['trace'] if state == 'TRIAL']
        lower, upper = 0, count
        for trial in trials:
            if trial != (lower + upper) // 2 or not lower < trial < upper:
                raise AssertionError(f'Incorrect SAR search step for code {target}')
            if target >= trial: lower = trial
            else:
                upper = trial
        if (lower, upper) != (target, target + 1):
            raise AssertionError(f'SAR search did not isolate code {target}')
    # This exercises the Python model only. The Verilog is not simulated here.
    return dict(passed=True, bits=bits, codes_verified=count, cycle_count=bits + 2,
                verified_by='python-golden-model')
