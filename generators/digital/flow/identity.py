# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Refuse unpinned digital programs and layout Python before implementation."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import importlib.metadata
import json
import os
import re
import subprocess

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'env'))


def verify():
    from check_tools import DIGITAL_COMMANDS, digital_pins
    from digital_tools import verify_programs
    from lock import load_lock
    from generators.klayout.manifest import executable, validate_manifest, check_python, check_version
    pins = validate_manifest()
    check_python(pins)
    check_version(importlib.metadata.version('klayout'),pins['tools']['klayout']['version'])
    inputs = load_lock()
    components = digital_pins(inputs)
    image = next(item['sha256'] for item in inputs if item['name']=='openroad')
    verify_programs(Path(executable('yosys')).parent.parent,image)
    versions = {'python':sys.version.split()[0], 'klayout':importlib.metadata.version('klayout')}
    # Digital probes need no disposable home. Run directly in the flow output
    # directory; the general environment checker creates scratch in kit build/.
    for name,(arguments,pattern,component) in DIGITAL_COMMANDS.items():
        result = subprocess.run([executable(name),*arguments],capture_output=True,text=True,check=True)
        matches = set(re.findall(pattern,result.stdout+result.stderr))
        if len(matches)!=1 or matches!={components[component]['version']}:
            raise ValueError('Pinned tool version mismatch: '+name)
        versions[name] = matches.pop()
    if not os.access(executable('yosys-abc'),os.X_OK):
        raise ValueError('Missing synthesis mapper')
    Path('tool-versions.json').write_text(json.dumps(versions,indent=2)+'\n')
    print('Digital image files: SHA-256 verified')
    print(json.dumps(versions,sort_keys=True))


if __name__ == '__main__':
    verify()
