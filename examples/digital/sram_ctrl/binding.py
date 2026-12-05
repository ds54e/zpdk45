# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the controller to one validated SRAM master."""
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parent
TOP = 'sram_ctrl'
INSTANCE = 'sram'


def roles(contract):
    return {port['role']: port for port in contract.data['ports_in_order']}


def read_latency(contract):
    """Edges from macro sampling to controller capture, for this interface."""
    data = contract.data
    if (data['version'] not in (1, 2) or data['sample']['edge'] != 'rising'
            or any(arc['type'] != 'rising_edge' for arc in data['timing']['propagation'])
            or data['scalar_bit_format'] != '%s[%d]'):
        raise ValueError('Unsupported SRAM contract: need rising-edge read data and Verilog bit names')
    # Both revisions update DOUT after the sampling edge. A flop can sample
    # that result on the next edge.
    return 1


def render_top(contract, *, crossed_address=False, clock_driver=None):
    read_latency(contract)
    ports = roles(contract)
    aw = ports['word_address']['width']
    dw = ports['write_data']['width']
    address = 'macro_address'
    if crossed_address:
        if aw != 2:
            raise ValueError('Crossed address control requires two address bits')
        address = '{macro_address[0], macro_address[1]}'

    def level(role, net):
        return net if ports[role]['active'] else '~' + net

    nets = {
        'clock': 'sram_clk' if clock_driver else 'clk',
        'select': level('select', 'macro_request'),
        'write_enable': level('write_enable', 'macro_write_enable'),
        'word_address': address,
        'write_data': 'macro_write_data',
        'read_data': 'macro_read_data',
        'primary_power': 'VDD',
        'primary_ground': 'VSS',
    }
    pins = ',\n'.join(f'    .{p["name"]}({nets[p["role"]]})' for p in contract.data['ports_in_order'])
    clock = (f'  wire sram_clk;\n  {clock_driver} sram_clock (.A(clk), .Y(sram_clk));\n'
             if clock_driver else '')
    return f'''// Generated from the SRAM contract.
module {TOP}(
  input wire clk, reset, request, write_enable,
  input wire [{aw - 1}:0] address,
  input wire [{dw - 1}:0] write_data,
  output wire [{dw - 1}:0] readback,
  inout wire VDD, VSS
);
  wire macro_request, macro_write_enable;
  wire [{aw - 1}:0] macro_address;
  wire [{dw - 1}:0] macro_write_data, macro_read_data;

  sram_ctrl_logic #(.ADDRESS_WIDTH({aw}), .DATA_WIDTH({dw})) controller (
    .clk(clk), .reset(reset), .request(request), .write_enable(write_enable),
    .address(address), .write_data(write_data), .readback(readback),
    .macro_request(macro_request), .macro_write_enable(macro_write_enable),
    .macro_address(macro_address), .macro_write_data(macro_write_data),
    .macro_read_data(macro_read_data)
  );

{clock}  {contract.data["master"]} {INSTANCE} (
{pins}
  );
endmodule
'''
