#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble a disposable container context from a verified local cache."""
from pathlib import Path
import argparse
import hashlib
import shutil
import subprocess
import tempfile

from lock import DEFAULT_LOCK, load_lock, verify_cache, verify_input

IMAGE_TAG = "zpdk45-tools"
LOCK_LABEL = "org.zpdk45.tools-lock-sha256"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--lock", default=DEFAULT_LOCK, type=Path)
    args = parser.parse_args()
    inputs = load_lock(args.lock)
    cache = args.cache.resolve()
    verify_cache(inputs, cache, files_only=True)
    base = next(i for i in inputs if i["name"] == "almalinux")
    verify_input(base, cache / base["filename"])
    digital = next(i for i in inputs if i["name"] == "openroad")
    verify_input(digital, cache / digital["filename"])
    env_dir = Path(__file__).resolve().parent
    # The first instruction must name the locked base image.
    recipe = env_dir.joinpath("Containerfile").read_text().splitlines()
    first_instruction = next((line for line in recipe
                              if line.strip() and not line.lstrip().startswith("#")), "")
    if first_instruction != "FROM " + base["image"]:
        raise ValueError("Containerfile FROM does not match the lock")
    build = env_dir.parent / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="image-", dir=build) as temporary:
        context = Path(temporary)
        shutil.copytree(env_dir, context / "env", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(args.lock, context / "env" / "tools.lock.json")
        shutil.copyfile(env_dir.parent / "Makefile", context / "Makefile")
        (context / "sources").mkdir()
        shutil.copyfile(env_dir.parent / digital["source"], context / digital["source"])
        (context / "cache").mkdir()
        for item in inputs:
            if item["kind"] == "file" or item["name"] == "openroad":
                shutil.copyfile(cache / item["filename"], context / "cache" / item["filename"])
        subprocess.run(["podman", "load", "--input", str(cache / base["filename"])], check=True)
        container_prefix = str(Path("/opt/zpdk45") / args.prefix)
        lock_digest = hashlib.sha256((context / "env/tools.lock.json").read_bytes()).hexdigest()
        subprocess.run(["podman", "build", "--pull=never", "--tag", IMAGE_TAG,
                        "--label", LOCK_LABEL + "=" + lock_digest,
                        "--volume", str(context / "cache") + ":/opt/zpdk45/cache:ro,Z",
                        "--build-arg", "TOOLS_PREFIX=" + container_prefix,
                        "--file", str(context / "env" / "Containerfile"), str(context)], check=True)


if __name__ == "__main__":
    main()
