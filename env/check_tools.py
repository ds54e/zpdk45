#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare tool versions and verify installed tool files."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from lock import (DEFAULT_LOCK, LIBRELANE_LOCK, LIBRELANE_WHEEL_DIR, librelane_wheel_inputs,
                  load_lock, verify_input)
from digital_tools import verify_programs


COMMANDS = {
    "klayout": (["-b", "-v"], r"(?m)^KLayout\s+(\d+\.\d+\.\d+)\s*$", None),
    "ngspice": (["--version"], r"\bngspice-(\d+\.\d+(?:\.\d+)?)\b", None),
    "xschem": (["--version", "--no_rcload"], r"\bXSCHEM\s+V(\d+\.\d+\.\d+)\b", None),
    "netgen": (["-batch"], r"(?m)^Netgen\s+(\d+\.\d+\.\d+)\s+compiled\b", None),
}

PYTHON_VERSIONS = """
import importlib.metadata
import json
import platform
print(json.dumps(dict(python=platform.python_version(), **{
    name: importlib.metadata.version(name) for name in ('numpy', 'scipy', 'klayout')
})))
"""

TK_VERSION = """
import tkinter
result = tkinter.Tcl().eval('expr {2+3}')
if result != '5':
    raise SystemExit(f"unexpected Tcl evaluation result {result!r}, expected '5'")
print(tkinter.TkVersion)
"""


def capture(command, stdin=None):
    environment = os.environ.copy()
    environment["QT_QPA_PLATFORM"] = "offscreen"
    # Version checks must not use an interactive display or hang at a prompt.
    environment.pop("DISPLAY", None)
    build = Path(__file__).resolve().parents[1] / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="version-", dir=build) as scratch:
        # Xschem initializes its per-user directory even for --version. Give
        # only the child process a disposable home; never alter the caller's
        # environment or initialize the user's real configuration.
        environment["HOME"] = scratch
        environment["TMPDIR"] = scratch
        result = subprocess.run([str(p) for p in command], input=stdin or "", text=True,
                                capture_output=True, timeout=30, env=environment, cwd=scratch)
    if result.returncode:
        raise ValueError((result.stdout + result.stderr).strip() or
                         "command exited " + str(result.returncode))
    return result.stdout + result.stderr


def compare(name, actual, pin):
    expected = pin["version"]
    observed = ".".join(actual.split(".")[:2]) if pin.get("version_match") == "major_minor" else actual
    matched = observed == expected
    print(f'{name}: {actual} (expected {expected}) {"OK" if matched else "FAIL"}')
    return matched


DIGITAL_COMMANDS = {
    "openroad": (["-version"], r"(?m)^([^\s]+)\s*$", "openroad"),
    "sta": (["-version"], r"(?m)^(\d+\.\d+\.\d+)\s*$", "opensta"),
    "yosys": (["-V"], r"(?m)^Yosys\s+(\S+)\s+\(git sha1 [^)]+\)", "yosys"),
}


def digital_pins(inputs):
    pin = next(item for item in inputs if item['name'] == 'openroad')
    record = json.loads((Path(__file__).resolve().parents[1] / pin['source']).read_text())
    if (not pin.get('install') or pin['sha256'] != record['sha256']
            or pin.get('components') != record['components']):
        raise ValueError('digital lock and source record disagree')
    return pin['components']


def check_digital(prefix, inputs, mode='required'):
    if mode == 'omit':
        present = [name for name in (*DIGITAL_COMMANDS, 'yosys-abc')
                   if (prefix / 'bin' / name).exists() or (prefix / 'bin' / name).is_symlink()]
        print('digital tools: ' + ('FAIL: present with digital=omit' if present else
                                  'absent (explicit digital=omit; analog checks still required)'))
        return not present
    pins = digital_pins(inputs)
    try:
        identity = next(item['sha256'] for item in inputs if item['name'] == 'openroad')
        verify_programs(prefix, identity)
        print('digital image files: SHA-256 verified')
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('digital image files: FAIL: ' + str(error))
        return False
    success = True
    for name, (arguments, pattern, component) in DIGITAL_COMMANDS.items():
        try:
            output = capture([prefix / 'bin' / name] + arguments)
            matches = set(re.findall(pattern, output))
            if len(matches) != 1:
                raise ValueError('no unambiguous version in output: ' + output.strip())
            success = compare(name, matches.pop(), pins[component]) and success
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(name + ': FAIL: ' + str(error))
            success = False
    if not os.access(prefix / 'bin/yosys-abc', os.X_OK):
        print('yosys-abc: FAIL: missing executable')
        success = False
    return success


def check(prefix, inputs, digital='required'):
    pins = {item["name"]: item for item in inputs}
    python = prefix / "bin" / "python"
    success = True
    try:
        wheels = librelane_wheel_inputs(inputs, load_lock(LIBRELANE_LOCK))
        wheel_dir = prefix / LIBRELANE_WHEEL_DIR
        expected = {wheel["filename"] for wheel in wheels}
        unexpected = {path.name for path in wheel_dir.iterdir()} - expected
        if unexpected:
            raise ValueError("unexpected directory entries: " + ", ".join(sorted(unexpected)))
        for wheel in wheels:
            verify_input(wheel, wheel_dir / wheel["filename"])
        print("LibreLane wheels: SHA-256 verified")
    except (OSError, ValueError, KeyError) as error:
        print("LibreLane wheels: FAIL: " + str(error))
        success = False
    if (prefix / "share" / "doc" / "xschem").exists():
        print("xschem documentation/examples: FAIL: unwanted installed files")
        success = False
    try:
        versions = json.loads(capture([python, "-I", "-c", PYTHON_VERSIONS]))
        for name, distribution in (("python", "python"), ("numpy", "numpy"),
                                   ("scipy", "scipy"), ("klayout-python", "klayout")):
            success = compare(name, versions[distribution], pins[name]) and success
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print("Python/packages: FAIL: " + str(error))
        success = False
    try:
        version = capture([python, "-I", "-c", TK_VERSION]).strip()
        print(f"Tk: {version} OK")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("Tk: FAIL: LibreLane requires tkinter from python3.12-tkinter. " + str(error))
        success = False
    for name, (arguments, pattern, stdin) in COMMANDS.items():
        try:
            output = capture([prefix / "bin" / name] + arguments, stdin)
            matches = set(re.findall(pattern, output))
            if len(matches) != 1:
                raise ValueError("no unambiguous version in output: " + output.strip())
            success = compare(name, matches.pop(), pins[name]) and success
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(name + ": FAIL: " + str(error))
            success = False
    try:
        success = check_digital(prefix, inputs, digital) and success
    except (OSError, ValueError, KeyError) as error:
        print("digital tools: FAIL: " + str(error))
        success = False
    return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--lock", default=DEFAULT_LOCK, type=Path)
    parser.add_argument("--digital", choices=("required", "omit"),
                        default=os.environ.get("TOOLS_DIGITAL", "required"))
    args = parser.parse_args()
    if args.digital not in ("required", "omit"):
        parser.error("TOOLS_DIGITAL must be required or omit")
    return 0 if check(args.prefix.resolve(), load_lock(args.lock), args.digital) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as error:
        sys.exit("version check failed: " + str(error))
