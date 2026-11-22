#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pack a skopeo directory without changing its pinned registry manifest."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import tarfile

from lock import load_lock, verify_image


def pack_image(directory, destination, item):
    directory = Path(directory)
    manifest = (directory / "manifest.json").read_bytes()
    identity = hashlib.sha256(manifest).hexdigest()
    if identity != item["sha256"]:
        raise ValueError("downloaded image manifest does not match the pinned digest")
    document = json.loads(manifest)
    media = document["mediaType"]
    repository = item["image"].split("@")[0]
    index = dict(schemaVersion=2, manifests=[dict(
        mediaType=media, digest="sha256:" + identity, size=len(manifest),
        annotations={"org.opencontainers.image.ref.name": repository + ":zpdk45-pinned"})])

    def add_bytes(archive, name, payload):
        member = tarfile.TarInfo(name)
        member.size = len(payload)
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(payload))

    # Some registry manifests use Docker media types. A direct skopeo copy to
    # OCI can convert them, changing their digest. Retain the original bytes
    # and descriptors instead; the importer supports both manifest encodings.
    with tarfile.open(destination, "w") as archive:
        add_bytes(archive, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        add_bytes(archive, "index.json", json.dumps(index).encode())
        add_bytes(archive, "blobs/sha256/" + identity, manifest)
        for path in sorted(directory.iterdir()):
            if len(path.name) == 64 and all(c in "0123456789abcdef" for c in path.name):
                if path.name == identity:
                    continue
                member = tarfile.TarInfo("blobs/sha256/" + path.name)
                member.size = path.stat().st_size
                member.mode = 0o644
                with path.open("rb") as stream:
                    archive.addfile(member, stream)
    verify_image(destination, identity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", required=True, type=Path)
    parser.add_argument("--filename", required=True)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    item = next(i for i in load_lock(args.lock) if i.get("filename") == args.filename)
    pack_image(args.directory, args.output, item)


if __name__ == "__main__":
    main()
