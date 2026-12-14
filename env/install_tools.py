#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the pinned tools from verified local inputs; never fetch dependencies."""

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from lock import (DEFAULT_LOCK, LIBRELANE_LOCK, LIBRELANE_WHEEL_DIR, librelane_wheel_inputs,
                  load_lock, verify_cache, verify_input)
import digital_tools

ENV_DIR = Path(__file__).resolve().parent
BUILD_ROOT = ENV_DIR.parent / "build"


def run(command, cwd=None, **kwargs):
    command = [str(part) for part in command]
    print("+ " + shlex.join(command), flush=True)
    return subprocess.run(command, cwd=cwd, check=True, **kwargs)


def extract_source(item, cache, destination):
    destination.mkdir()
    archive = cache / item["filename"]
    command = ["tar", "-xzf", archive, "-C", destination]
    if item["name"] == "ngspice":
        # Keep this list aligned with the rehearsed clean-room extraction.
        exclusions = ("*/examples", "*/tests", "*/test*", "*.cir", "*.sp", "*.mod", "*.lib")
        run(command + ["--exclude=" + pattern for pattern in exclusions])
        # Configure needs these templates; XSPICE needs its C preprocessing input.
        run(command + ["--wildcards", "*/Makefile.in", "*/spinit.in",
                       "*/src/xspice/icm/*/cfunc.mod"])
    else:
        run(command)
    roots = list(destination.iterdir())
    if len(roots) != 1 or not roots[0].is_dir():
        raise ValueError("expected a single source directory: " + item["name"])
    return roots[0]


def check_rpm(cache, pins, scratch):
    # A private trust database permits signature verification without root or
    # changing the host's trusted keys. The key bytes are already hash checked.
    database = scratch / "rpmdb"
    database.mkdir()
    # Keep RPM in the caller's SELinux domain so it can access this database
    # from a plain shell as well as an already restricted build process.
    rpm = ["setpriv", "--no-new-privs", "--", "rpm", "--dbpath", database]
    run(rpm + ["--initdb"])
    run(rpm + ["--import", cache / pins["klayout-key"]["filename"]])
    result = run(rpm + ["--checksig", cache / pins["klayout"]["filename"]],
                 capture_output=True, text=True)
    print(result.stdout, end="", flush=True)
    if "digests signatures OK" not in result.stdout:
        raise ValueError("KLayout RPM signature was not verified")


def install_klayout(cache, pins, prefix):
    # RPM's executable uses /usr/lib64/klayout as its RPATH. Preserve the RPM
    # tree privately and supply its libraries through a prefix-local launcher.
    root = prefix / "libexec" / "klayout-rpm"
    root.mkdir(parents=True, exist_ok=True)
    with subprocess.Popen(["rpm2cpio", str(cache / pins["klayout"]["filename"])],
                          stdout=subprocess.PIPE) as producer:
        try:
            run(["cpio", "-idm", "--quiet", "--no-absolute-filenames"],
                cwd=root, stdin=producer.stdout)
        finally:
            producer.stdout.close()
        if producer.wait() != 0:
            raise ValueError("KLayout RPM extraction failed")
    launcher = prefix / "bin" / "klayout"
    launcher.write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\n'
        'tool_prefix=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)\n'
        'rpm_root=$tool_prefix/libexec/klayout-rpm/usr\n'
        'export LD_LIBRARY_PATH="$rpm_root/lib64/klayout${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
        'exec "$rpm_root/bin/klayout" "$@"\n')
    launcher.chmod(0o755)


def install_librelane_wheels(cache, wheels, prefix):
    destination = prefix.resolve()
    for part in LIBRELANE_WHEEL_DIR.parts:
        destination /= part
        if destination.is_symlink():
            raise ValueError(f"symlink in LibreLane wheel directory path: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Validate every staged copy before publishing any wheel.
    with tempfile.TemporaryDirectory(prefix=".librelane-wheels-", dir=destination.parent) as scratch:
        staging = Path(scratch)
        expected = set()
        for item in wheels:
            filename = item["filename"]
            shutil.copyfile(cache / filename, staging / filename)
            verify_input(item, staging / filename)
            expected.add(filename)
        destination.mkdir(exist_ok=True)
        obsolete = [entry for entry in destination.iterdir() if entry.name not in expected]
        for entry in obsolete:
            if not entry.is_symlink() and entry.is_dir():
                raise IsADirectoryError(f"unexpected directory in LibreLane wheel directory: {entry}")
        for wheel in staging.iterdir():
            wheel.replace(destination / wheel.name)
        for entry in obsolete:
            entry.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--lock", default=DEFAULT_LOCK, type=Path)
    parser.add_argument("--jobs", default=2, type=int)
    parser.add_argument("--digital", choices=("required", "omit"),
                        default=os.environ.get("TOOLS_DIGITAL", "required"))
    parser.add_argument("--clean-build", action="store_true",
                        help="remove this installation's build scratch after success")
    parser.add_argument("--librelane-wheels-only", action="store_true",
                        help="verify and copy just the LibreLane wheels from the cache")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if args.digital not in ("required", "omit"):
        parser.error("TOOLS_DIGITAL must be required or omit")
    inputs = load_lock(args.lock)
    wheel_inputs = load_lock(LIBRELANE_LOCK)
    cache, prefix = args.cache.resolve(), args.prefix.resolve()
    if prefix == cache or cache in prefix.parents or prefix in cache.parents:
        raise ValueError("prefix and cache must be separate directories")
    if args.librelane_wheels_only:
        wheels = librelane_wheel_inputs(inputs, wheel_inputs)
        verify_cache(wheels, cache)
        install_librelane_wheels(cache, wheels, prefix)
        return
    # Verify ALL install inputs before creating a prefix or invoking a builder.
    verify_cache(inputs, cache, files_only=True)
    verify_cache(wheel_inputs, cache, files_only=True)
    wheels = librelane_wheel_inputs(inputs, wheel_inputs)
    pins = {item["name"]: item for item in inputs}
    python = pins["python"]["package"]
    result = run([python, "-I", "-c", "import platform; print(platform.python_version())"],
                 capture_output=True, text=True)
    actual = result.stdout.strip()
    if ".".join(actual.split(".")[:2]) != pins["python"]["version"]:
        raise ValueError("distribution Python does not match the lock")
    BUILD_ROOT.mkdir(exist_ok=True)
    # Retain source and build logs for diagnosis, always outside tracked files.
    scratch = Path(tempfile.mkdtemp(prefix="tools-", dir=BUILD_ROOT))
    print("Build directory: " + str(scratch), flush=True)
    if args.digital == "omit":
        if any((prefix / "bin" / name).exists() for name in digital_tools.PROGRAMS):
            raise ValueError("digital=omit requires a prefix without digital tools")
        digital = None
    else:
        digital = digital_tools.prepare(pins["openroad"], cache, scratch)
    temporary = scratch / "tmp"
    temporary.mkdir()
    os.environ["TMPDIR"] = str(temporary)
    check_rpm(cache, pins, scratch)
    run([python, "-I", "-m", "venv", prefix])
    requirements = scratch / "requirements.txt"
    requirements.write_text("".join(
        f'{item["distribution"]}=={item["version"]} --hash=sha256:{item["sha256"]}\n'
        for item in inputs if "distribution" in item))
    run([prefix / "bin" / "python", "-I", "-m", "pip", "--isolated", "install",
         "--no-index", "--find-links", cache, "--require-hashes", "--only-binary=:all:",
         "--no-cache-dir", "--disable-pip-version-check", "-r", requirements])
    install_librelane_wheels(cache, wheels, prefix)
    for name in ("ngspice", "xschem", "netgen"):
        source = extract_source(pins[name], cache, scratch / name)
        configure = ["./configure", "--prefix=" + str(prefix)]
        if name == "ngspice":
            configure += ["--no-create", "--with-x=no", "--without-readline", "--disable-debug"]
            run(configure, cwd=source)
            run(["./config.status"], cwd=source)
            run(["make", "-C", "src", "-j" + str(args.jobs)], cwd=source)
            run(["make", "-C", "src", "install-binPROGRAMS"], cwd=source)
        else:
            run(configure, cwd=source)
            run(["make", "-j" + str(args.jobs)], cwd=source)
            run(["make", "install"], cwd=source)
            if name == "xschem":
                # Upstream's library install also copies third-party examples
                # into the documentation tree. Remove that whole tree, including
                # documentation left by earlier installations into this prefix.
                documentation = prefix / "share" / "doc" / "xschem"
                if documentation.exists():
                    shutil.rmtree(documentation)
    install_klayout(cache, pins, prefix)
    if digital is not None:
        digital_tools.install(digital, prefix)
    run([sys.executable, ENV_DIR / "check_tools.py", "--prefix", prefix, "--lock", args.lock,
         "--digital", args.digital])
    if args.clean_build:
        shutil.rmtree(scratch)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit("tool installation failed: " + str(error))
