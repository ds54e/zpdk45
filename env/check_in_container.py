#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the tracked working tree with the matching offline tool image."""
import sys
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import uuid

from image import IMAGE_TAG, LOCK_LABELS

ROOT = Path(__file__).resolve().parents[1]
WORKDIR = "/opt/zpdk45/check"
COMMAND = """set -eu
tar --extract --no-same-owner --no-same-permissions --file -
export HOME="$PWD"
export TOOLS_CACHE="$PWD/build/cache"
status=0
make pdk && make check || status=$?
printf '%s\\n' "$status" > .container-check-status
exit "$status"
"""


class Terminated(Exception):
    """Stop the runner without being retried as an interrupted system call."""


def add_runtime_archive(archive, cache, lock_bytes):
    """Ship only the ngspice bytes identified by the snapshotted tool lock."""
    pins = [item for item in json.loads(lock_bytes)["inputs"] if item["name"] == "ngspice"]
    if len(pins) != 1 or pins[0]["kind"] != "file":
        raise ValueError("expected one locked ngspice file")
    pin, = pins
    name = pin["filename"]
    if not name or name in (".", "..") or Path(name).name != name:
        raise ValueError("invalid ngspice archive filename")
    payload = (cache / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != pin["sha256"]:
        raise ValueError("SHA-256 mismatch: " + name)
    member = tarfile.TarInfo("build/cache/" + name)
    member.size = len(payload)
    member.uid = member.gid = 65532
    archive.addfile(member, io.BytesIO(payload))


def snapshot(root, stream, *, cache=None):
    """Archive tracked contents and, for a run, the verified runtime input."""
    environment = dict(os.environ)
    for variable in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        environment.pop(variable, None)
    listing = subprocess.run(["git", "ls-files", "--cached", "-z"], cwd=root, env=environment,
                             check=True, stdout=subprocess.PIPE).stdout
    lock_digests = {}
    with tarfile.open(fileobj=stream, mode="w", dereference=True) as archive:
        for raw in sorted(set(listing.split(b"\0")) - {b""}):
            name = os.fsdecode(raw)
            parts = PurePosixPath(name).parts
            if not parts or parts[0] in ("build", ".git") or ".." in parts or name.startswith("/"):
                raise ValueError("refusing non-source archive entry: " + name)
            if any(root.joinpath(*parts[:index]).is_symlink() for index in range(1, len(parts))):
                raise ValueError("refusing tracked entry through a directory symlink: " + name)
            path = root / name
            if not path.exists() and not path.is_symlink():
                # A tracked deletion is part of the working tree, too.
                continue
            # Dereference hard links only: symbolic links remain links.
            archive.dereference = not path.is_symlink()
            member = archive.gettarinfo(str(path), arcname=name)
            if not (member.isfile() or member.issym()):
                raise ValueError("unsupported tracked entry: " + name)
            member.uid = member.gid = 65532
            member.uname = member.gname = ""
            member.mode = 0o755 if member.mode & 0o111 else 0o644
            if member.isfile():
                with path.open("rb") as source:
                    if name in LOCK_LABELS:
                        payload = source.read()
                        lock_digests[name] = hashlib.sha256(payload).hexdigest()
                        member.size = len(payload)
                        archive.addfile(member, io.BytesIO(payload))
                        if cache is not None and name == "env/tools.lock.json":
                            add_runtime_archive(archive, cache, payload)
                    else:
                        archive.addfile(member, source)
            else:
                archive.addfile(member)
    missing = LOCK_LABELS.keys() - lock_digests.keys()
    if missing:
        raise ValueError("tracked regular lock files required: " + ", ".join(sorted(missing)))
    stream.seek(0)
    return lock_digests


def matching_image(lock_digests):
    result = subprocess.run(["podman", "image", "inspect", IMAGE_TAG],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    rebuild = "Rebuild with make image using this tree's tool and LibreLane locks."
    if result.returncode:
        raise ValueError("tool image is missing or cannot be inspected. " + rebuild)
    try:
        image = json.loads(result.stdout)[0]
        labels = image["Config"].get("Labels") or {}
        identity = image["Id"]
        if not isinstance(labels, dict) or not isinstance(identity, str) or not identity:
            raise ValueError("invalid image labels or identity")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise ValueError("invalid tool image metadata. " + rebuild) from error
    for path, label in LOCK_LABELS.items():
        if labels.get(label) != lock_digests[path]:
            raise ValueError("tool image lock label is missing or differs for " + path + ". " + rebuild)
    # Use the inspected identity so a concurrent retag cannot change the tools.
    return identity


def run(root=ROOT):
    output = root / "build/container"
    if output.is_symlink():
        output.unlink()
    else:
        # Invalidate success before a failed removal can leave stale reports.
        (output / "outcome").unlink(missing_ok=True)
        if output.exists():
            shutil.rmtree(output)
    output.mkdir(parents=True)
    # Also covers refusals and interruption before a container completes.
    (output / "outcome").write_text("could-not-run\n")
    status = run_checks(root, output)
    (output / "outcome").write_text(("pass", "fail", "could-not-run")[status] + "\n")
    return status


def run_checks(root, output):
    extra = shlex.split(os.environ.get("ZPDK45_PODMAN_ARGS", ""))
    build = root / "build"
    # The archive goes over stdin, never through a working-tree bind mount.
    with tempfile.TemporaryFile(dir=build) as stream:
        cache = root / os.environ.get("TOOLS_CACHE", "build/cache")
        lock_digests = snapshot(root, stream, cache=cache)
        identity = matching_image(lock_digests)
        name = "zpdk45-check-" + uuid.uuid4().hex
        interrupted = False
        try:
            result = subprocess.run([
                "podman", "run", "--pull=never", "--interactive",
                "--network=none", "--user=65532:65532", "--name", name,
                "--workdir", WORKDIR, *extra, identity, "sh", "-c", COMMAND,
            ], stdin=stream)
            inspected = subprocess.run(["podman", "container", "inspect", name],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                actual = json.loads(inspected.stdout)[0]["Image"]
                same_image = actual.removeprefix("sha256:") == identity.removeprefix("sha256:")
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                same_image = False
            if inspected.returncode or not same_image:
                raise ValueError("container could not start with the inspected tool image; "
                                 "check ZPDK45_PODMAN_ARGS")
            # A completion record distinguishes an actual check exit (including
            # reserved Podman codes) from a runtime/startup failure.
            status_path = output / ".container-check-status"
            copied = subprocess.run(["podman", "cp", name + ":" + WORKDIR +
                                     "/.container-check-status", str(status_path)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if copied.returncode or not status_path.is_file():
                raise ValueError("container could not start or finish the check command")
            record = status_path.read_bytes()
            status = result.returncode
            if not 0 <= status <= 255 or record != f"{status}\n".encode("ascii"):
                raise ValueError("container runtime and check exit status disagree")
            copy_failed = False
            for source, destination in (("build/checks", "checks"),
                                        ("docs/status.md", "status.md"),
                                        ("docs/status.inputs.toml", "status.inputs.toml"),
                                        ("docs/limits.md", "limits.md")):
                copy = subprocess.run(["podman", "cp", name + ":" + WORKDIR + "/" + source,
                                       str(output / destination)])
                copy_failed |= copy.returncode != 0
            if copy_failed:
                print("container results are incomplete; see build/container", file=sys.stderr)
                if status == 0:
                    return 2
            return int(status != 0)
        except Terminated:
            interrupted = True
            raise
        finally:
            previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                # Retry after interruption: Podman may have been starting the
                # named container when the first removal was issued.
                for _ in range(2 if interrupted else 1):
                    subprocess.run(["podman", "rm", "--force", name],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            finally:
                signal.signal(signal.SIGTERM, previous)


def main():
    def terminated(signum, frame):
        # Raising unwinds subprocess.run and executes the named-container cleanup.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise Terminated("terminated; removing the check container")

    previous = signal.signal(signal.SIGTERM, terminated)
    try:
        return run()
    except Exception as error:
        print("container check: " + " ".join(str(error).splitlines()), file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
