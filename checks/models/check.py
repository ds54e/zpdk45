#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproduce shipped target measurements and detect the shifted-threshold control."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import json
import re
from checks.common import main
from checks.models import tt_targets


def run(out):
    tt_targets.BUILD=out
    def reproduce(arguments, filename, failure):
        path = out/filename
        path.unlink(missing_ok=True)
        code = tt_targets.main(arguments)
        result = json.loads(path.read_text())
        if (result.get('execution') != 'RUN' or 'error' in result
                or result.get('verdict') not in ('PASS', 'FAIL')):
            raise RuntimeError(result.get('error', 'Target checker could not run'))
        assert code == 0, failure
        return result
    good = reproduce([], 'tt_targets.json', 'Target reproduction failed')
    bad = reproduce(['--negative-control'], 'tt_targets-negative.json', 'Threshold control was not detected')
    asymmetric = reproduce(['--asymmetry-control'], 'tt_targets-asymmetry.json', 'Source capacitance control was not detected')
    assert asymmetric['negative_control_detected']
    assert good['verdict']=='PASS' and bad['verdict']=='FAIL' and bad['negative_control_detected']
    versions=dict(good['tool_versions'])
    versions['ngspice']=re.search(r'ngspice-([0-9.]+)',versions['ngspice'])[1]
    return dict(counts=dict(measurements=len(good['rows']),targets_met=good['pass_count'],
                           known_target_misses=good['fail_count'],negative_controls=2),
                tool_versions=versions,
                limits=[f"Reproduces {len(good['rows'])} shipped measurements; {good['fail_count']} published target misses remain."])


if __name__=='__main__':raise SystemExit(main('models',run))
