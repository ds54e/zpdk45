# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""LibreLane steps using the kit's native tools on LibreLane state views."""
from dataclasses import replace
from pathlib import Path
import re
import tempfile

from librelane.common import Path as LanePath
from librelane.config import Variable
from librelane.state import DesignFormat
from librelane.steps import Step, StepError
from librelane.steps.klayout import StreamOut as KLayoutStreamOut
from librelane.steps.openroad import OpenROADStep

from checks.common import job_budget
from generators.digital.flow import scripts
from generators.digital.flow.validate import timing, timing_met
from generators.digital.flow.run import Runner, StageFailure
from generators.digital.library import LibraryError
from generators.digital.platform.choices import SYNTH_DONT_USE
from generators.klayout.manifest import executable
from .generate import OPENROAD, timing_views

PNR_SDC = next(var for var in OpenROADStep.config_vars if var.name == 'PNR_SDC_FILE')

SYNTH_JSON = DesignFormat('zpdk45_synth_json', 'json', 'ZPDK45 synthesis connectivity')
DESIGN_BUFFERS = DesignFormat('zpdk45_design_buffers', 'txt', 'ZPDK45 signal repair buffers')
CLOCK_REPAIR_BUFFERS = DesignFormat('zpdk45_clock_repair_buffers', 'txt', 'ZPDK45 clock repair buffers')
for view in (SYNTH_JSON, DESIGN_BUFFERS, CLOCK_REPAIR_BUFFERS):
    view.register()


class NativeStep(Step):
    @property
    def kit(self):
        return Path(self.config['PDK_ROOT'])/self.config['PDK']

    def sdc(self):
        if self.config['PNR_SDC_FILE'] is None:
            raise StepError(f'{self.id} requires PNR_SDC_FILE')
        return Path(self.config['PNR_SDC_FILE']).resolve()

    def libraries(self):
        try:
            return timing_views(self.kit, self.config)
        except LibraryError as exc:
            raise StepError(str(exc)) from exc

    def openroad(self, runner, name, script, *, inputs=(), outputs=()):
        try:
            return runner.openroad(name, script, executable('openroad'), inputs=inputs, outputs=outputs)
        except StageFailure as exc:
            raise StepError(f'OpenROAD {name} failed. See {runner.out/name}.log') from exc


@Step.factory.register()
class Synthesis(NativeStep):
    id = 'ZPDK45.Synthesis'
    name = 'ZPDK45 native synthesis'
    inputs = []
    outputs = [DesignFormat.NETLIST, SYNTH_JSON]
    config_vars = [Variable('VERILOG_FILES', list[LanePath], 'Verilog RTL source files')]

    def run(self, state_in, **kwargs):
        top = self.config['DESIGN_NAME']
        sources = [Path(path).resolve() for path in self.config['VERILOG_FILES']]
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', top) or not sources:
            raise StepError('ZPDK45 synthesis requires a simple top identifier and Verilog sources')
        late = self.libraries()['tt'][1]
        exclusion = Path(self.config['SYNTH_EXCLUDED_CELL_FILE'])
        if tuple(exclusion.read_text().split()) != SYNTH_DONT_USE:
            raise StepError('Incorrect ZPDK45 synthesis exclusion list')
        runner = Runner(self.step_dir, [*sources, late, exclusion], job_budget())
        script = runner.out/'synthesis.ys'
        script.write_text(scripts.synthesis(top, sources, late))
        try:
            runner.stage('synthesis', [executable('yosys'), '-s', str(script)], [script],
                         outputs=['synth.v', 'synth.json'])
        except StageFailure as exc:
            raise StepError(f'Yosys synthesis failed. See {runner.out/"synthesis.log"}') from exc
        return {DesignFormat.NETLIST: LanePath(runner.out/'synth.v'),
                SYNTH_JSON: LanePath(runner.out/'synth.json')}, {}


@Step.factory.register()
class Placement(NativeStep):
    """Keep the tap reservations, repair inventories and legalization in one step."""

    id = 'ZPDK45.Placement'
    name = 'ZPDK45 tapped placement, CTS and repair'
    inputs = [DesignFormat.NETLIST]
    outputs = [DesignFormat.ODB, DESIGN_BUFFERS, CLOCK_REPAIR_BUFFERS]
    config_vars = [PNR_SDC, Variable('HOLD_DONT_TOUCH', list[str],
                                    'Nets protected during hold repair', default=[])]

    def run(self, state_in, **kwargs):
        netlist = Path(state_in[DesignFormat.NETLIST]).resolve()
        sdc = self.sdc()
        pairs = self.libraries()
        typical, slow, fast = pairs['tt'][1], pairs['ss'][1], pairs['ff'][0]
        # These native stages share scratch files (including the scaled-floorplan
        # marker). A retried placement must start with an empty directory.
        placement = tempfile.mkdtemp(prefix='placement-', dir=self.step_dir)
        runner = Runner(placement, [netlist, sdc, typical, slow, fast], job_budget())
        (runner.out/'synth.v').symlink_to(netlist)
        outputs = {'floorplan': ['floorplan.odb'], 'placement': ['placed.odb', 'placement-buffers.txt'],
                   'clock-tree': ['clock.odb', 'clock-repair-buffers.txt'],
                   'post-clock-repair': ['electrical.odb', 'design-buffers.txt']}
        stages = dict(scripts.stages(self.kit, self.config['DESIGN_NAME'], typical, sdc,
                                     slow_liberty=slow))
        # Native clock wire repair runs only with a scaled floorplan.
        stages['clock-tree'] += ('if {![file exists scaled-floorplan.tsv]} {\n'
                                 ' close [open clock-repair-buffers.txt w]\n}\n')
        for name, files in outputs.items():
            self.openroad(runner, name, stages[name], outputs=files)
        protected = self.config['HOLD_DONT_TOUCH']
        self.openroad(runner, 'hold-repair',
                      scripts.hold_repair(self.kit, fast, sdc, protected, database='electrical.odb'),
                      outputs=['hold.odb'])
        self.openroad(runner, 'hold-check', scripts.hold_check(self.kit, fast, sdc, protected))
        return {DesignFormat.ODB: LanePath(runner.out/'hold.odb'),
                DESIGN_BUFFERS: LanePath(runner.out/'design-buffers.txt'),
                CLOCK_REPAIR_BUFFERS: LanePath(runner.out/'clock-repair-buffers.txt')}, {
            'zpdk45__scaled_floorplan': int((runner.out/'scaled-floorplan.tsv').is_file())}


@Step.factory.register()
class PowerGrid(NativeStep):
    """Generate the native grid on a placed OpenDB state."""

    id = 'ZPDK45.PowerGrid'
    name = 'ZPDK45 power grid'
    inputs = [DesignFormat.ODB]
    outputs = [DesignFormat.ODB, DesignFormat.DEF]
    config_vars = [Variable('PDN_CFG', LanePath, 'Native ZPDK45 PDN Tcl script', pdk=True)]

    def run(self, state_in, **kwargs):
        odb = Path(state_in[DesignFormat.ODB]).resolve()
        pdn = Path(self.config['PDN_CFG'])
        if pdn.resolve() != (self.kit/OPENROAD/'pdn.tcl').resolve():
            raise StepError('Expected the installed ZPDK45 PDN script')
        typical = self.libraries()['tt'][1]
        runner = Runner(self.step_dir, [odb, pdn, typical], job_budget())
        # Native power_grid selects its strap pitch from the floorplan marker.
        # LibreLane carries this decision across step directories in its state.
        marker = runner.out/'scaled-floorplan.tsv'
        if state_in.metrics.get('zpdk45__scaled_floorplan', odb.with_name(marker.name).is_file()):
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
        script = scripts.power_grid(self.kit, typical, None, odb) + 'write_def power.def\n'
        log = self.openroad(runner, 'power-grid', script, outputs=['power.odb', 'power.def'])
        for net in ('VDD', 'VSS'):
            if log.splitlines().count(f'[INFO PSM-0040] All shapes on net {net} are connected.') != 1:
                raise StepError(f'Incomplete ZPDK45 power grid check for {net}')
        return {DesignFormat.ODB: LanePath(runner.out/'power.odb'),
                DesignFormat.DEF: LanePath(runner.out/'power.def')}, {}


@Step.factory.register()
class Timing(NativeStep):
    """Estimate nominal parasitics once and report early/late timing per corner."""

    id = 'ZPDK45.Timing'
    name = 'ZPDK45 paired timing'
    inputs = [DesignFormat.ODB]
    outputs = [DesignFormat.SPEF]
    config_vars = [PNR_SDC]

    def run(self, state_in, **kwargs):
        sdc = self.sdc()
        odb = Path(state_in[DesignFormat.ODB]).resolve()
        rc_inputs = [self.kit/OPENROAD/name for name in ('config.mk', 'rc.tcl')]
        pairs = self.libraries()
        runner = Runner(self.step_dir, [odb, sdc, *rc_inputs], job_budget())
        database = runner.out/'routed.odb'
        database.unlink(missing_ok=True)
        database.symlink_to(odb)
        late = pairs['tt'][1]
        self.openroad(runner, 'parasitics', scripts.parasitics(self.kit, late, sdc),
                      inputs=[late], outputs=['nominal.spef'])
        metrics = {}
        for corner, pair in pairs.items():
            log = self.openroad(runner, f'timing-{corner}', scripts.timing(self.kit, pair, sdc),
                                inputs=pair)
            result = timing(log)
            if not timing_met(result, electrical=corner == 'tt'):
                raise StepError(f'ZPDK45 routed timing failed at {corner}. See timing-{corner}.log')
            metrics.update({f'zpdk45__{name}__corner:{corner}': value for name, value in result.items()
                            if value is not None})
        return {DesignFormat.SPEF: {'*': LanePath(runner.out/'nominal.spef')}}, metrics


@Step.factory.register()
class StreamOut(KLayoutStreamOut):
    """Use the installed stream-out conflict policy for merging exact masters."""

    id = 'ZPDK45.StreamOut'
    name = 'ZPDK45 KLayout stream-out'
    config_vars = [replace(var, pdk=True) if var.name == 'KLAYOUT_CONFLICT_RESOLUTION' else var
                   for var in KLayoutStreamOut.config_vars]
