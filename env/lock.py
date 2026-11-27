#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared lock-file and cache validation (standard library only, no network)."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

DEFAULT_LOCK = Path(__file__).with_name("tools.lock.json")
LIBRELANE_LOCK = Path(__file__).with_name("librelane.lock.json")
LIBRELANE_SOURCE = "sources/librelane-3.0.17.json"
LIBRELANE_WHEEL_DIR = Path("share/zpdk45/librelane-wheels")


def load_lock(path=DEFAULT_LOCK):
    data = json.loads(Path(path).read_text())
    if data.get("schema_version") != 1 or data.get("platform") != "linux/amd64":
        raise ValueError("unsupported lock schema or platform")
    inputs = data["inputs"]
    names, filenames = set(), set()
    for item in inputs:
        for key in ("name", "version", "url", "license", "source", "kind"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ValueError("missing lock field: " + key)
        if item["name"] in names:
            raise ValueError("duplicate input name")
        names.add(item["name"])
        if item["kind"] not in ("file", "image", "distribution"):
            raise ValueError("unsupported input kind")
        if item["kind"] == "distribution":
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise ValueError("invalid SHA-256")
        filename = item["filename"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", filename):
            raise ValueError("unsafe cache filename")
        if filename in filenames:
            raise ValueError("duplicate cache filename")
        filenames.add(filename)
        if item["kind"] == "image":
            if item["image"].rsplit("@sha256:", 1)[-1] != item["sha256"]:
                raise ValueError("image digest disagrees with SHA-256")
        elif not item["url"].startswith("https://"):
            raise ValueError("file downloads require HTTPS")
        if "commit" in item:
            if not re.fullmatch(r"[0-9a-f]{40}", item["commit"]):
                raise ValueError("invalid git commit")
            if item["commit"] not in item["url"]:
                raise ValueError("source URL must identify the pinned commit")
    return inputs


def librelane_wheel_inputs(tool_inputs, wheel_inputs):
    """Match the LibreLane lock and the tool lock's KLayout wheel to the source record."""
    record = json.loads((DEFAULT_LOCK.parent.parent / LIBRELANE_SOURCE).read_text())
    expected = {
        "klayout-python" if package["name"] == "klayout" else "librelane-wheel-" + package["name"]: package
        for package in record["packages"]
    }
    wheels = {item["name"]: item for item in wheel_inputs}
    klayout = next((item for item in tool_inputs if item["name"] == "klayout-python"), None)
    if (klayout is None or "klayout-python" in wheels
            or wheels.keys() | {"klayout-python"} != expected.keys()):
        raise ValueError("LibreLane wheel lock and source record list different packages")
    wheels["klayout-python"] = klayout
    for name, package in expected.items():
        item = wheels[name]
        shared = name == "klayout-python"
        source = record["klayout_record"] if shared else LIBRELANE_SOURCE
        if (item["kind"] != "file" or item["source"] != source
                or (not shared and "distribution" in item)
                or any(item[field] != package[field]
                       for field in ("version", "filename", "url", "sha256", "license"))):
            raise ValueError("LibreLane wheel lock and source record disagree: " + name)
    return list(wheels.values())


def digest(stream):
    result = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        result.update(block)
    return result.hexdigest()


def verify_image(path, expected):
    """Check the preserved registry manifest and every OCI archive blob."""
    with tarfile.open(path) as archive:
        members = {}
        for member in archive:
            path_name = PurePosixPath(member.name)
            if path_name.is_absolute() or ".." in path_name.parts:
                raise ValueError("unsafe OCI member name")
            name = str(path_name)
            if name in members or member.issym() or member.islnk():
                raise ValueError("duplicate or linked OCI member")
            members[name] = member
        index = json.load(archive.extractfile(members["index.json"]))
        roots = index["manifests"]
        if len(roots) != 1 or roots[0]["digest"] != "sha256:" + expected:
            raise ValueError("OCI manifest does not match the pinned image digest")
        blobs = {}
        for name, member in members.items():
            if name.startswith("blobs/") and member.isfile():
                parts = name.split("/")
                if len(parts) != 3 or parts[1] != "sha256":
                    raise ValueError("unsupported OCI blob")
                with archive.extractfile(member) as stream:
                    actual = digest(stream)
                if parts[2] != actual:
                    raise ValueError("OCI blob SHA-256 mismatch")
                blobs["sha256:" + actual] = member
        pending = list(roots)
        visited = set()
        while pending:
            descriptor = pending.pop()
            identity = descriptor["digest"]
            member = blobs[identity]
            if descriptor["size"] != member.size:
                raise ValueError("OCI blob size mismatch")
            if identity in visited:
                continue
            visited.add(identity)
            media = descriptor["mediaType"]
            if "manifest" in media or "index" in media:
                document = json.load(archive.extractfile(member))
                pending.extend(document.get("manifests", []))
                pending.extend(document.get("layers", []))
                if "config" in document:
                    pending.append(document["config"])


def verify_input(item, path):
    if item["kind"] == "image":
        verify_image(path, item["sha256"])
    else:
        with Path(path).open("rb") as stream:
            actual = digest(stream)
        if actual != item["sha256"]:
            raise ValueError("SHA-256 mismatch: " + item["filename"])


def verify_cache(inputs, cache, files_only=False, existing=False):
    for item in inputs:
        if item["kind"] == "distribution" or (files_only and item["kind"] == "image"):
            continue
        path = Path(cache) / item["filename"]
        if existing and not path.exists():
            continue
        verify_input(item, path)
        print("verified " + item["filename"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "list"))
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--existing", action="store_true")
    parser.add_argument("--files-only", action="store_true")
    args = parser.parse_args()
    inputs = load_lock(args.lock)
    if args.action == "verify":
        if args.cache is None:
            parser.error("verify requires --cache")
        verify_cache(inputs, args.cache, args.files_only, args.existing)
    else:
        for item in inputs:
            if item["kind"] == "distribution" or (args.files_only and item["kind"] == "image"):
                continue
            print("\t".join((item["kind"], item["filename"],
                             item.get("image", item["url"]))))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        sys.exit("cache validation failed: " + str(error))
