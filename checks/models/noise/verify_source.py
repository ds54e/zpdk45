# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the noise equation source record against a local ngspice archive."""
import hashlib
import json
import tarfile

from checks.common import ROOT

CACHED_ARCHIVE = 'ngspice-44.2.tar.gz'


def verify(archive, record):
    members = record['noise_equation_reference']['members']
    expected = {member['path']: member['sha256'] for member in members}
    if not expected or len(expected) != len(members):
        raise ValueError('empty or duplicate member in noise source record')
    with archive.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != record['sha256']:
            raise ValueError('archive SHA-256 mismatch')
        stream.seek(0)
        seen = set()
        with tarfile.open(fileobj=stream, mode='r|gz') as source:
            for member in source:
                if member.name in expected:
                    if member.name in seen or not member.isfile():
                        raise ValueError(f'invalid archive member: {member.name}')
                    with source.extractfile(member) as contents:
                        digest = hashlib.file_digest(contents, 'sha256').hexdigest()
                    if digest != expected[member.name]:
                        raise ValueError(f'member SHA-256 mismatch: {member.name}')
                    seen.add(member.name)
        if missing := expected.keys() - seen:
            raise ValueError(f'missing archive members: {sorted(missing)}')
    return len(seen)


def verify_cached(cache):
    archive = cache/CACHED_ARCHIVE
    if not archive.exists():
        return dict(status='not run', reason='source archive absent from cache')
    record = json.loads((ROOT/'sources/ngspice-44.2.json').read_text())
    return dict(status='pass', verified_members=verify(archive, record))
