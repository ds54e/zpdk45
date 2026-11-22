# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Portable identities and atomic JSON receipts."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile

from generators.digital.stdcells.generate import build, cdl

from ..config import CORNERS, ROOT
from ..record import MODELS, digest
from .config import GRIDS


def json_bytes(value):
    return (json.dumps(value, indent=2, allow_nan=False) + '\n').encode()


def identity(value):
    return digest(json.dumps(value, sort_keys=True, allow_nan=False).encode())


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temp = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def grid_entry(name):
    grid = GRIDS[name]
    return dict(name=name, slews_ps=list(grid.slews_ps), loads_ff=list(grid.loads_ff))


def common_inputs(grid):
    files = [ROOT/'models/lib'/name for name in MODELS]
    files.append(ROOT/'env/tools.lock.json')
    files.extend(sorted((ROOT/'generators/digital/liberty').rglob('*.py')))
    return dict(grid=grid_entry(grid), configuration=identity(CORNERS),
                files={path.relative_to(ROOT).as_posix(): digest(path.read_bytes()) for path in files})


def cell_inputs(specs):
    return {name: dict(netlist=digest(cdl(build(name)).encode()), contract=identity(spec))
            for name, spec in specs.items()}
