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
REPO_SEGMENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
REGISTRY_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
IMAGE_REFERENCE = re.compile(
    rf"(?:(?:{REGISTRY_LABEL}(?:\.{REGISTRY_LABEL})*|\[[0-9a-fA-F:]+\])(?::[0-9]+)?/)?"
    rf"(?:{REPO_SEGMENT}/)*{REPO_SEGMENT}(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
    r"@sha256:([0-9a-f]{64})"
)
MEDIA_TYPE_NAME = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
OCI_MEDIA_TYPE = re.compile(rf"{MEDIA_TYPE_NAME}/{MEDIA_TYPE_NAME}")
IMAGE_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
IMAGE_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)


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
            reference = item.get("image")
            match = IMAGE_REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
            if match is None:
                raise ValueError("invalid pinned image reference")
            if match[1] != item["sha256"]:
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


def open_oci_member(archive, members, name):
    member = members.get(name)
    if member is None:
        raise ValueError("missing OCI member: " + name)
    if not member.isreg():
        raise ValueError("OCI member is not a regular file: " + name)
    stream = archive.extractfile(member)
    if stream is None:
        raise ValueError("unreadable OCI member: " + name)
    return stream


def reject_oci_json_constant(value):
    raise ValueError("invalid OCI JSON constant: " + value)


def read_oci_json(archive, members, name):
    with open_oci_member(archive, members, name) as stream:
        return json.load(stream, parse_constant=reject_oci_json_constant)


def read_oci_document(archive, members, name):
    document = read_oci_json(archive, members, name)
    if not isinstance(document, dict) or document.get("schemaVersion") != 2:
        raise ValueError("invalid OCI manifest or index: " + name)
    return document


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
        layout = read_oci_json(archive, members, "oci-layout")
        if not isinstance(layout, dict) or layout.get("imageLayoutVersion") != "1.0.0":
            raise ValueError("invalid OCI image layout version")
        roots = read_oci_document(archive, members, "index.json").get("manifests")
        if (not isinstance(roots, list) or (len(roots) == 1
                and (not isinstance(roots[0], dict) or "digest" not in roots[0]))):
            raise ValueError("OCI manifest does not match the pinned image digest")
        if len(roots) != 1 or roots[0]["digest"] != "sha256:" + expected:
            raise ValueError("OCI manifest does not match the pinned image digest")
        blobs = {}
        for name, member in members.items():
            if name == "blobs" or name.startswith("blobs/"):
                if name in ("blobs", "blobs/sha256") and member.isdir():
                    continue
                parts = name.split("/")
                if len(parts) != 3 or parts[1] != "sha256":
                    raise ValueError("unsupported OCI blob")
                with open_oci_member(archive, members, name) as stream:
                    actual = digest(stream)
                if parts[2] != actual:
                    raise ValueError("OCI blob SHA-256 mismatch")
                blobs["sha256:" + actual] = name

        def checked_blob(descriptor):
            if not isinstance(descriptor, dict) or not isinstance(descriptor.get("digest"), str):
                raise ValueError("invalid OCI blob descriptor")
            name = blobs.get(descriptor["digest"])
            if name is None:
                raise ValueError("missing OCI blob: " + descriptor["digest"])
            size = descriptor.get("size")
            if type(size) is not int or size != members[name].size:
                raise ValueError("OCI blob size mismatch")
            media = descriptor.get("mediaType")
            if not isinstance(media, str) or OCI_MEDIA_TYPE.fullmatch(media) is None:
                raise ValueError("missing or invalid OCI descriptor mediaType")
            return name, media

        pending = list(roots)
        visited = set()
        while pending:
            descriptor = pending.pop()
            name, media = checked_blob(descriptor)
            if media not in IMAGE_MANIFEST_TYPES + IMAGE_INDEX_TYPES:
                raise ValueError("unexpected OCI manifest or index mediaType: " + media)
            if (name, media) in visited:
                continue
            document = read_oci_document(archive, members, name)
            if document.get("mediaType", media) != media:
                raise ValueError("OCI manifest or index mediaType disagrees with its descriptor")
            visited.add((name, media))
            if media in IMAGE_INDEX_TYPES:
                children = document.get("manifests")
                if not isinstance(children, list) or "config" in document or "layers" in document:
                    raise ValueError("invalid OCI image index")
                pending.extend(children)
            else:
                layers = document.get("layers")
                if not isinstance(layers, list) or not layers or "manifests" in document:
                    raise ValueError("invalid OCI image manifest layers")
                checked_blob(document.get("config"))
                for layer in layers:
                    checked_blob(layer)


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
