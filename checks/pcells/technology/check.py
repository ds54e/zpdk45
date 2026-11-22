#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Load generated reader mapping, layer properties and PCells in the application."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import json
from checks.common import ROOT,main,command
from generators.klayout.manifest import executable,validate_manifest


def run(out):
    result=out/'application.json';result.unlink(missing_ok=True)
    command([executable('klayout'),'-b','-r',ROOT/'checks/pcells/application.py',
             '-rd','root='+str(ROOT),'-rd','out='+str(out)],out/'application.log')
    counts=json.loads(result.read_text())
    assert counts['layer_purposes']>0 and counts['families']>0 and counts['negative_controls']>0
    return dict(counts=counts,tool_versions={'klayout':validate_manifest()['tools']['klayout']['version']})


if __name__=='__main__':raise SystemExit(main('pcells/technology',run))
