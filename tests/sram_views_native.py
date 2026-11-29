# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run with the pinned Yosys after make pdk and the routed core check."""
import os
from pathlib import Path
import re
import shutil
from tempfile import mkdtemp
import unittest

from checks.common import BUILD, ROOT, write_json
from checks.sram.functional import check
from checks.sram.functional.scoreboard import compare_trace, expected_trace, stimulus
from env.lock import load_lock
from generators.klayout.manifest import check_version, executable
from generators.sram.install import verify_views
from tests.hvt_fit_fixture import guarded_run

# Loaded Yosys version probes took up to 0.392 s. Use the 2 s floor.
YOSYS_VERSION_SECONDS = 2


def yosys_version(work):
    result = guarded_run([executable('yosys'), '-V'], capture_output=True, text=True,
                         env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'},
                         timeout=YOSYS_VERSION_SECONDS, operation='SRAM Yosys version probe',
                         timing_log=work / 'fixture-timings.log')
    log = work / 'yosys-version.log'
    log.write_text(result.stdout + '\n' + result.stderr)
    if result.returncode:
        raise RuntimeError('Native command failed. See ' + str(log.relative_to(ROOT)))
    version, = re.findall(r'\bYosys (\S+)', result.stdout)
    return version


class SramNativeViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(mkdtemp(prefix='sram-native-', dir=ROOT / 'build'))
        cls.kit = cls.work / 'relocated kit'
        shutil.copytree(ROOT / 'build/pdk', cls.kit)
        cls.contract, (_, _, _, behavior, stub) = verify_views(cls.kit)
        # The accepted helpers put scripts and reports beside their source path.
        # Links let Yosys consume the installed files without writing into the kit.
        cls.behavior = cls.work / behavior.name
        cls.stub = cls.work / stub.name
        cls.behavior.symlink_to(behavior)
        cls.stub.symlink_to(stub)
        cls.version = yosys_version(cls.work)
        digital = next(pin for pin in load_lock() if pin['name'] == 'openroad')
        check_version(cls.version, digital['components']['yosys']['version'])
        port = next(port for port in cls.contract.data['ports_in_order'] if port['role'] == 'read_data')
        cls.bits = cls.contract.port_bits[port['name']]

    def test_clocked_behavior_and_explicit_blackbox_instance(self):
        contract = self.contract
        for view, blackbox in ((self.behavior, False), (self.stub, True)):
            check.check_view(check.elaborate(view, view.stem), contract, blackbox=blackbox)
        data = contract.data
        words, width = data['words'], data['bits_per_word']
        level = int(data['sample']['edge'] == 'rising')
        samples = tuple(stimulus(words, width, level))
        observed = check.simulate(self.behavior, contract, samples)
        compare_trace(samples, expected_trace(samples, words, width, level), observed, self.bits)
        check.check_caller(self.stub, contract)
        verify_views(self.kit)
        write_json(self.work / 'views.json', dict(clock_samples=len(samples), synthesized_instances=1,
                                                 yosys=self.version))

    def test_replays_the_accepted_core_history(self):
        core = BUILD / 'sram/core'
        receipt = BUILD / 'sram/functional' / check.CORE_RECEIPT
        histories = check.load_core_replay(core, core.with_suffix('.json'), receipt, self.contract)
        replay = {}
        for corner, (samples, measured) in histories.items():
            known = check.replay_corner(self.behavior, self.contract, samples, measured, corner, self.bits)
            replay[corner] = dict(cycles=len(measured), compared_transistor_bits=known)
        verify_views(self.kit)
        write_json(self.work / 'replay.json', replay)
