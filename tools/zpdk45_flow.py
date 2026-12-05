# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run predictive synthesis, clock tree, routing, layout merge and three-corner timing.

All stage logs and the SHA-256 input receipt are written below --out.
The output directory must be empty. DRC and LVS are separate kit commands.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from tools.zpdk45_drc import Parser, CLIError, add_timeout_argument
from generators.digital.flow.run import run, StageFailure, ROOT
from checks.common import job_budget


def main(argv=None):
    parser = Parser(description=__doc__,allow_abbrev=False)
    parser.add_argument('--top',required=True)
    parser.add_argument('--verilog',nargs='+',action='extend',required=True)
    parser.add_argument('--sdc',required=True)
    parser.add_argument('--out',required=True)
    parser.add_argument('--pdk',default=ROOT/'build/pdk')
    parser.add_argument('--macro-manifest', type=Path,
                        help='route-only macro and clock-driver views and placement declaration')
    parser.add_argument('--hold-dont-touch', metavar='NET', action='append', default=[],
                        help='protect an exact synthesized net name from hold repair (repeatable)')
    add_timeout_argument(parser, 'stage')
    try:
        args = parser.parse_args(argv)
        run(args.top,args.verilog,args.sdc,args.out,args.pdk,job_budget(),
            hold_dont_touch=args.hold_dont_touch, timeout=args.timeout,
            macro_manifest=args.macro_manifest)
        return 0
    except (CLIError,StageFailure,ValueError,OSError) as error:
        print(str(error),file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
