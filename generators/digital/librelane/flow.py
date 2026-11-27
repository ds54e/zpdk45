# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Core RTL-to-GDS flow with the kit's tapped placement and verification."""
import argparse
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
import sys

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from librelane.config import InvalidConfig
from librelane.flows import FlowError, FlowException, SequentialFlow
from librelane.steps import Step
from librelane.steps.openroad import GlobalRouting, DetailedRouting, CheckAntennas

from checks.common import job_budget
from .install import LIBRELANE_VERSION
from .steps import Placement, PowerGrid, StreamOut, Synthesis, Timing
from .verification import DRC, LVS, RoutedCDL


@Step.factory.register()
class JumperRouting(DetailedRouting):
    # TIELO supplies the diffusion reference. Repair may insert only jumpers.
    id = 'ZPDK45.DetailedRouting'
    config_vars = [replace(var, pdk=True) if var.name == 'DRT_ANTENNA_REPAIR_JUMPER_ONLY' else var
                   for var in DetailedRouting.config_vars]


class CoreFlow(SequentialFlow):
    Steps = [Synthesis, Placement, PowerGrid, GlobalRouting, JumperRouting, CheckAntennas,
             RoutedCDL, Timing, StreamOut, DRC, LVS]


def load_flow(config, kit):
    if version('librelane') != LIBRELANE_VERSION:
        raise ValueError(f'ZPDK45 requires LibreLane {LIBRELANE_VERSION}')
    kit = kit.absolute()
    return CoreFlow(str(config.absolute()), pdk_root=str(kit.parent), pdk=kit.name,
                    config_override_strings=[f'DRT_THREADS={job_budget()}'])


def start_flow(flow, out, **kwargs):
    # LibreLane otherwise writes under the directory holding the design config.
    out.mkdir(parents=True, exist_ok=False)
    return flow.start(_force_run_dir=str(out.absolute()), **kwargs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('config', type=Path, help='LibreLane design configuration')
    parser.add_argument('--pdk', type=Path, required=True, help='Path to the installed ZPDK45 kit')
    parser.add_argument('--out', type=Path, required=True, help='New directory for flow results')
    args = parser.parse_args(argv)
    try:
        start_flow(load_flow(args.config, args.pdk), args.out)
    except InvalidConfig as error:
        print('\n'.join(error.errors), file=sys.stderr)
        return 1
    except (FlowError, FlowException, OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
