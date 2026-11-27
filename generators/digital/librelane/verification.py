# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the routed LibreLane state with the kit's cell library and KLayout decks."""
import json
from pathlib import Path
from subprocess import CalledProcessError

from librelane.common import Path as LanePath
from librelane.state import DesignFormat
from librelane.steps import Step, StepError

from checks.common import ROOT, job_budget
from generators.digital.flow import physical, scripts
from generators.digital.flow.run import Runner
from generators.digital.flow.validate import connectivity
from generators.digital.library import LIBERTY_PATH
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from tools.zpdk45_drc import report_complete, report_counts
from tools.zpdk45_lvs import read_netgen_report
from .steps import CLOCK_REPAIR_BUFFERS, DESIGN_BUFFERS, SYNTH_JSON, NativeStep


@Step.factory.register()
class RoutedCDL(NativeStep):
    id = 'ZPDK45.RoutedCDL'
    name = 'ZPDK45 routed connectivity and CDL'
    inputs = [DesignFormat.ODB, SYNTH_JSON, DESIGN_BUFFERS, CLOCK_REPAIR_BUFFERS]
    outputs = [DesignFormat.CDL]

    def run(self, state_in, **kwargs):
        for metric in ('route__drc_errors', 'route__antenna_violation__count',
                       'antenna__violating__nets', 'antenna__violating__pins'):
            if state_in.metrics.get(metric) != 0:
                raise StepError(f'Routed verification requires zero {metric}, got {state_in.metrics.get(metric)}')
        odb = Path(state_in[DesignFormat.ODB]).resolve()
        synth = Path(state_in[SYNTH_JSON])
        repairs = [Path(state_in[view]) for view in (DESIGN_BUFFERS, CLOCK_REPAIR_BUFFERS)]
        runner = Runner(self.step_dir, [odb, synth, *repairs], job_budget())
        self.openroad(runner, 'inventory', f'read_db {scripts.quote(odb)}\ncheck_placement -verbose\n'
                      + scripts.INVENTORY, outputs=['inventory.tsv'])
        cells, pins, ports, counts = physical.inventory(runner.out/'inventory.tsv')
        top = self.config['DESIGN_NAME']
        try:
            verified = connectivity(json.loads(synth.read_text()), top, cells, pins, ports,
                                    scripts.tap_master(self.kit/'libs.tech/openroad'),
                                    *(path.read_text().splitlines() for path in repairs))
        except ValueError as exc:
            raise StepError(f'ZPDK45 routed connectivity failed: {exc}') from exc
        cdl = runner.out/'routed.cdl'
        physical.write_cdl(top, cells, pins, ports, self.kit/LIBERTY_PATH.parent, cdl)
        return {DesignFormat.CDL: LanePath(cdl)}, {
            f'zpdk45__{name}': value for name, value in dict(verified, unwired_nets=counts['UNWIRED']).items()}


@Step.factory.register()
class DRC(NativeStep):
    id = 'ZPDK45.DRC'
    name = 'ZPDK45 KLayout DRC'
    inputs = [DesignFormat.GDS]
    outputs = []

    def run(self, state_in, **kwargs):
        deck = self.kit/'libs.tech/klayout/drc/zpdk45.drc'
        report = Path(self.step_dir)/'routed.lyrdb'
        report.unlink(missing_ok=True)
        self.run_subprocess([executable('klayout'), '-b', '-r', str(deck),
                             '-rd', f'input={state_in[DesignFormat.GDS]}', '-rd', f'report={report}'])
        tech = load_tech(self.kit/'tech')
        counts, warnings = report_counts(report, tech)
        report_complete(report, deck, tech)
        errors = {rule: count for rule, count in counts.items() if rule not in warnings and count}
        if errors:
            raise StepError(f'ZPDK45 DRC violations: {errors}')
        return {}, {'klayout__drc_error__count': 0,
                    'zpdk45__density_warnings': sum(counts[rule] for rule in warnings)}


@Step.factory.register()
class LVS(NativeStep):
    id = 'ZPDK45.LVS'
    name = 'ZPDK45 KLayout extraction and Netgen comparison'
    inputs = [DesignFormat.GDS, DesignFormat.CDL]
    outputs = []

    def run(self, state_in, **kwargs):
        top = self.config['DESIGN_NAME']
        report = Path(self.step_dir)/'lvs.rpt'
        report.unlink(missing_ok=True)
        command = [executable('python'), str(ROOT/'tools/zpdk45_lvs.py'),
                   '--layout', str(state_in[DesignFormat.GDS]),
                   '--routed-netlist', str(state_in[DesignFormat.CDL]), '--cell', top,
                   '--netgen-setup', str(self.kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'),
                   '--report', str(report)]
        # Exit 1 carries a completed comparison report from the kit command.
        code = self.run_subprocess(command, check=False)['returncode']
        if code not in (0, 1):
            raise CalledProcessError(code, command)
        comparison = read_netgen_report(report.read_bytes(), top)
        if not comparison['matches']:
            raise StepError('ZPDK45 routed LVS mismatch')
        if code:
            raise CalledProcessError(code, command)
        return {}, {'zpdk45__matched_mos': comparison['layout_mos']}
