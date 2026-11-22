#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Simulate one conversion with the pre-layout four-bit converter."""
import argparse
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, job_budget
from checks.digital.paths.spice import Simulator
from checks.mixed import converter
from checks.mixed.check import simulate as run_ngspice
from checks.mixed.measurement import assess
from generators.digital.flow import scripts
from generators.digital.flow.run import Runner
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.klayout.manifest import executable

DEFAULT_VIN = 0.625
DEFAULT_OUT = Path('build/converter')


def input_voltage(text):
    message = f'expected an input voltage from {converter.LO:g} to {converter.HI:g} V'
    try:
        voltage = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(message) from None
    if not voltage.is_finite() or not Decimal(str(converter.LO)) <= voltage <= Decimal(str(converter.HI)):
        raise argparse.ArgumentTypeError(message)
    return float(voltage)


def convert(vin, work):
    pdk = ROOT/'build/pdk'
    if not (pdk/LIBERTY_PATH).is_dir():
        raise ValueError('Build the kit with make pdk before running a conversion.')
    top = 'ramp_ctrl'
    rtl = ROOT/f'examples/digital/{top}/{top}.v'
    liberty = read_libraries(pdk/LIBERTY_PATH).path(converter.CORNER)
    flow = Runner(work/'flow', [rtl, liberty], job_budget())
    synthesis = flow.out/'synthesis.ys'
    synthesis.write_text(scripts.synthesis(top, [rtl], liberty), encoding='utf-8')
    flow.stage('synthesis', [executable('yosys'), '-s', synthesis], [synthesis], ['synth.v', 'synth.json'])
    module = json.loads((flow.out/'synth.json').read_text(encoding='utf-8'))['modules'][top]

    design = converter.connections()
    converter.verify_supplies(design)
    cdl, order, _ = converter.libraries(work, pdk, module, design)
    circuit, probes, model = converter.compose(design, order, pdk/'libs.tech/ngspice', vin)
    simulator = Simulator(work/'spice', model, cdl, run_ngspice, corner=converter.CORNER)
    trace = simulator.trace('converter', circuit, probes, converter.END_PS, step=converter.STEP_PS)
    return assess(trace, vin), simulator.directory/'converter.dat'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--vin', type=input_voltage, default=DEFAULT_VIN, metavar='VOLTS',
                        help=f'input voltage, {converter.LO:g} to {converter.HI:g} V '
                             f'(default: {DEFAULT_VIN:g})')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT, metavar='DIRECTORY',
                        help=f'parent directory for the run files (default: {DEFAULT_OUT})')
    args = parser.parse_args(argv)
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix='run-', dir=args.out))
        result, waveform = convert(args.vin, work)
    except (AssertionError, OSError, RuntimeError, ValueError) as error:
        print(f'Conversion failed: {error}', file=sys.stderr)
        return 1
    print(f'Code: {result["code"]}')
    print(f'Done edge: {result["done_edge"]}')
    print(f'Waveform: {waveform}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
