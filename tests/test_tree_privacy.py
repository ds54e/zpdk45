# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Refuse machine-specific paths, addresses and credentials without Git."""
import gzip
import json
import os
from pathlib import Path
import re
import tempfile
import unittest

from tests.text_privacy import (INTERNAL_HOST, IPV4_ADDRESS, PRIVATE_KEY_HEADER,
                                TOKEN, has_email_address, private_ipv4)

ROOT = Path(__file__).resolve().parents[1]
HOME_PREFIX = re.compile(
    r"(?:(?<![\w./-])|(?<=file://))/(?:"
    r"""(?:home|users)/[^/\s<>"'\x60\\]+(?:/|(?<!\.)(?=\.*(?:[\s<>"'\x60]|$)))|root/)"""
    r'|(?<!\w)[a-z]:(?:\\{1,2}|/)users(?:\\{1,2}|/)', re.I)
SUFFIX_HOST = re.compile(INTERNAL_HOST, re.I)
IPV4 = re.compile(IPV4_ADDRESS)
NON_TEXT = re.compile(r'[\x00-\x08\x0e-\x1f]')  # Binary control bytes outside text whitespace.

ROOT_EXEMPTIONS = {
    '.git': 'Local Git metadata or worktree pointer.',
    'build': 'Generated build products and check output.',
    'logs': 'Ignored local tool logs.',
    'reviews': 'Ignored local reviews.',
}
CACHE_DIR = '__pycache__'  # Ignored Python bytecode cache at any depth.
BINARY_FILES = {
    # Flat rectangular gate layouts for the high-threshold marker tests.
    'tests/fixtures/threshold-coupons.gds': 'invalid text encoding',
}
EXTRACTION_QUALIFICATION = 'generators/pex/qualification.json.gz'
COMPRESSED_JSON = {'checks/pex/complete_reference.json.gz',
                   'checks/pex/complete_memory_trials.json.gz',
                   'generators/pex/complete_qualification.json.gz',
                   'generators/pex/v55_complete_qualification.json.gz',
                   EXTRACTION_QUALIFICATION}


def compressed_strings(path, *, single_object=False):
    """Scan decoded keys and string values, including JSON escape sequences."""
    strings = set()
    def visit(value):
        if isinstance(value,str):
            strings.add(value)
        elif isinstance(value,dict):
            strings.update(value)
            for child in value.values():
                visit(child)
        elif isinstance(value,list):
            for child in value:
                visit(child)
    with gzip.open(path,'rt',encoding='utf-8') as stream:
        if single_object:
            line = stream.readline()
            document = json.loads(line) if line else None
            if not isinstance(document, dict) or stream.read(1):
                raise ValueError(f'{path.name}: expected a single JSON object')
            visit(document)
        else:
            for line in stream:
                visit(json.loads(line))
    return '\n'.join(sorted(strings))


CONTROL_LINES = {
    'tests/test_user_guide.py': {
        "'host names': 'labbuild." "internal',": 'Deliberate internal host in the guide vocabulary test.',
    },
}


def text_files(root, skipped, *, ignore=None):
    for directory, dirs, files in os.walk(root):
        folder = Path(directory)
        if folder == root:
            dirs[:] = [name for name in dirs if not name.startswith('.') and name not in ROOT_EXEMPTIONS]
            files = [name for name in files if name not in ROOT_EXEMPTIONS]
        if ignore is not None:
            dirs[:] = [name for name in dirs if not ignore(folder/name)]
            files = [name for name in files if not ignore(folder/name)]
        # Inspect a symlink's recorded target without following it.
        links = [name for name in dirs if (folder/name).is_symlink()]
        dirs[:] = [name for name in dirs if name != CACHE_DIR and name not in links]
        for name in files + links:
            path = folder/name
            if path.is_symlink():
                yield path, os.readlink(path)
            elif path.is_file():
                relative = path.relative_to(root).as_posix()
                if relative in COMPRESSED_JSON:
                    yield path, compressed_strings(path, single_object=relative == EXTRACTION_QUALIFICATION)
                    continue
                data = path.read_bytes()
                try:
                    if data.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
                        text = data.decode('utf-32')
                    elif data.startswith((b'\xff\xfe', b'\xfe\xff')):
                        text = data.decode('utf-16')
                    else:
                        text = data.decode('utf-8-sig')
                except UnicodeDecodeError:
                    skipped[relative] = 'invalid text encoding'
                    continue
                if NON_TEXT.search(text):
                    skipped[relative] = 'binary control bytes'
                else:
                    yield path, text


def privacy_scan(root):
    findings = []
    skipped = {}
    for path, text in text_files(root, skipped):
        relative = path.relative_to(root).as_posix()
        exempt = CONTROL_LINES.get(relative, {})
        for number, line in enumerate(text.splitlines(), 1):
            if line.strip() in exempt:
                continue
            if HOME_PREFIX.search(line):
                findings.append(f'{relative}:{number}: home-directory prefix')
            if SUFFIX_HOST.search(line):
                findings.append(f'{relative}:{number}: internal host name')
            if any(private_ipv4(match) for match in IPV4.finditer(line)):
                findings.append(f'{relative}:{number}: private IPv4 address')
            if has_email_address(line):
                findings.append(f'{relative}:{number}: email address')
            if TOKEN.search(line):
                findings.append(f'{relative}:{number}: token')
            if PRIVATE_KEY_HEADER.search(line):
                findings.append(f'{relative}:{number}: private-key header')
    return sorted(findings), skipped


SYNTHETIC_TOKEN = 'gh' + 'p_' + 'a' * 36


class TreePrivacyTests(unittest.TestCase):
    def test_repository_text_has_no_paths_addresses_or_credentials(self):
        findings, skipped = privacy_scan(ROOT)
        self.assertEqual(findings, [])
        self.assertEqual(skipped, BINARY_FILES)

    def test_compressed_wire_measurements_scan_keys_and_values(self):
        host = 'bench.'+'internal'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in COMPRESSED_JSON:
                path = root/name
                path.parent.mkdir(parents=True,exist_ok=True)
                record = {host: [host]}
                document = record if name == EXTRACTION_QUALIFICATION else [record]
                path.write_bytes(gzip.compress(json.dumps(document).encode()))
            findings,skipped = privacy_scan(root)
            self.assertEqual(findings,sorted(f'{name}:1: internal host name' for name in COMPRESSED_JSON))
            self.assertFalse(skipped)

    def test_compressed_extraction_measurements_scan_keys_and_nested_values(self):
        name = 'generators/pex/qualification.json.gz'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / name
            path.parent.mkdir(parents=True)
            for label, document in (
                ('object key', {SYNTHETIC_TOKEN: 1}),
                ('nested value', {'measurements': [[SYNTHETIC_TOKEN]]}),
            ):
                with self.subTest(location=label):
                    path.write_bytes(gzip.compress(json.dumps(document).encode('utf-8')))
                    self.assertEqual(privacy_scan(root), ([f'{name}:1: token'], {}))

            path.write_bytes(gzip.compress(json.dumps({'measurements': [[1, 'nominal']]}).encode('utf-8')))
            self.assertEqual(privacy_scan(root), ([], {}))

            path.write_bytes(b'broken gzip')
            with self.assertRaises(gzip.BadGzipFile):
                privacy_scan(root)

    def test_compressed_extraction_measurements_require_one_object(self):
        name = 'generators/pex/qualification.json.gz'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / name
            path.parent.mkdir(parents=True)
            for label, data in (
                ('zero-byte file', b''),
                ('empty gzip', gzip.compress(b'')),
                ('array', gzip.compress(b'[]\n')),
                ('multiple records', gzip.compress(b'{}\n{}\n')),
            ):
                with self.subTest(case=label):
                    path.write_bytes(data)
                    with self.assertRaisesRegex(ValueError, 'expected a single JSON object'):
                        privacy_scan(root)

            path.write_bytes(gzip.compress(b'{}\n'))
            self.assertEqual(privacy_scan(root), ([], {}))

    def test_text_scan_detects_paths_hosts_and_private_addresses(self):
        paths = [f'/{base}/example/project' for base in ('home', 'Users')]
        paths += ['/root' + '/project', 'C:' + r'\Users' + r'\example',
                  'file://' + paths[0], 'C:' + r'\\Users' + r'\\example', 'C:' + '/Users' + '/example']
        paths += [f'/{base}/example{ending}' for base in ('home', 'Users')
                  for ending in (' next', '"', "'", '.', '..', '...', '')]
        hosts = ['lab-build.' + 'local', 'lab2.site.' + 'home.arpa']
        addresses = ['.'.join(octets) for octets in (
            ('010', '000', '0', '1'), ('172', '016', '0', '1'), ('192', '168', '01', '1'),
        )]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'build').mkdir()
            (root/'build/generated.txt').write_text('\n'.join(paths), encoding='utf-8')
            (root/'archive').write_bytes(gzip.compress(addresses[0].encode()))
            (root/'binary.txt').write_bytes(b'\0' + addresses[0].encode())
            (root/'extensionless').write_text('\n'.join(paths + hosts + addresses), encoding='utf-8')
            (root/'public.txt').write_text(
                'Path.home, .private, github.com, 172.32.0.1, 192.0.2.1 and 10.0.0.256\n',
                encoding='utf-8')
            findings, skipped = privacy_scan(root)
            self.assertEqual(findings, sorted(
                f'extensionless:{line}: {kind}'
                for line, kind in enumerate(
                    ['home-directory prefix'] * len(paths)
                    + ['internal host name'] * len(hosts)
                    + ['private IPv4 address'] * len(addresses), 1)
            ))
            self.assertEqual(skipped, {
                'archive': 'invalid text encoding',
                'binary.txt': 'binary control bytes',
            })

    def test_text_scan_refuses_mail_tokens_and_private_key_headers(self):
        names = ('email address', 'token', 'private-key header')
        controls = (
            ('<mailto:build+logs@' + 'mail.example.org.dev>', 'build@' + 'example.co.uk.'),
            (SYNTHETIC_TOKEN, 'git' + 'hub_pat_' + 'a' * 82,
             'gl' + 'pat-' + 'A1' * 10, 'xo' + 'xb-' + '1' * 12 + '-abcd',
             'sk-' + 'proj-' + 'A1' * 15, 'sk_' + 'live_' + 'A1' * 12,
             'AK' + 'IA' + 'A1' * 8, 'AI' + 'za' + 'a' * 35,
             'hf_' + 'A1' * 17, 'npm_' + 'a2' * 18, 'pypi-' + 'AB_' * 40,
             'ya29.' + 'a2-' * 18,
             'Authorization: Bearer ' + '.'.join(('aGVhZGVy', 'cGF5bG9hZA', 'c2lnbmF0dXJl')),
             'authorization: bearer\t' + '.'.join(('aGVhZGVy', 'cGF5bG9hZA==', 'c2lnbg==')),
             'https://' + 'hooks.slack.com/services/' + '/'.join(
                 ('T' + '1' * 10, 'B' + '2' * 10, 'a3' * 12)),
             'https://' + 'discord.com/api/v10/webhooks/' + '1' * 18 + '/' + 'a3' * 32),
            tuple('-----BEGIN ' + key + '-----' for key in (
                'PRIVATE KEY', 'OPENSSH PRIVATE KEY', 'RSA PRIVATE KEY',
                'ENCRYPTED PRIVATE KEY', 'PGP PRIVATE KEY BLOCK',
            )),
        )
        reserved = ('example.com', 'sub.example.NET', 'example.org', 'mail.example',
                    'example.test', 'site.invalid', 'mail.localhost')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lines = [f'contact@{domain}' for domain in reserved]
            lines += ['@decorator', 'sk-live', 'hf_', 'npm_', 'pypi-', 'ya29.',
                      'Bearer ' + '.'.join(('only', 'two')), '-----BEGIN ' + 'PUBLIC KEY-----']
            expected = []
            for kind, values in zip(names, controls):
                for value in values:
                    lines.append(value)
                    expected.append(f'fixture:{len(lines)}: {kind}')
            (root/'fixture').write_text('\n'.join(lines), encoding='utf-8')
            self.assertEqual(privacy_scan(root), (sorted(expected), {}))

    def test_markdown_hosts_in_prose_and_code(self):
        host = 'lab.site.' + 'local'
        cases = (
            ('prose', f'Connect to {host}.\n', 1),
            ('code span', f'Use `{host}`.\n', 1),
            ('shell command', f'```sh\nping {host}\n```\n', 2),
            ('YAML value', f'```yaml\nserver: {host}\n```\n', 2),
            ('URL in code', f'Visit `https://{host}/`.\n', 1),
            ('unpaired backticks', f'An open ` span.\n\nConnect to {host}.\n\nAn open ` span.\n', 3),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for label, content, line in cases:
                with self.subTest(case=label):
                    (root/'guide.md').write_text(content, encoding='utf-8')
                    self.assertEqual(privacy_scan(root), ([f'guide.md:{line}: internal host name'], {}))


class ReceiptAclTests(unittest.TestCase):
    def test_parent_audits_access_and_default_acl_entries(self):
        import errno
        import struct
        from unittest.mock import patch

        from tools import _receipt_io as receipt

        def pack(entries):
            return struct.pack('<I', 2) + b''.join(
                struct.pack('<HHI', tag, perm, 0xffffffff) for tag, perm in entries)

        owner, group, mask, other = (1, 7), (4, 0), (16, 0), (32, 0)
        private_acl = pack((owner, group, other))
        group_write_acls = (pack((owner, (4, 2), mask, other)), pack((owner, group, (16, 2), other)))
        other_write_acl = pack((owner, group, (32, 7)))
        rejected = (*group_write_acls, other_write_acl, pack((owner, group, group, other)),
                    pack((owner, other, group)), pack((owner, other)), pack((owner, group, (32, 8))),
                    pack((owner, (2, 0), group, mask, other)), pack((owner, group, (8, 0), mask, other)),
                    private_acl[:-1], private_acl[:-4] + struct.pack('<I', 0))
        cases = [(private_acl, False, True)] + [(acl, False, False) for acl in rejected]
        cases += [(acl, True, True) for acl in group_write_acls] + [(other_write_acl, True, False)]

        def getxattr(fd, name):
            if name == attribute:
                return acl
            raise OSError(errno.ENODATA, 'Absent ACL')

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            with receipt.open_directory(parent) as fd:
                for kind in ('access', 'default'):
                    attribute = f'system.posix_acl_{kind}'
                    for acl, private, accepted in cases:
                        with self.subTest(kind=kind, acl=acl.hex(), private=private), \
                                patch.object(os, 'getxattr', getxattr), \
                                patch.object(receipt, 'private_group', return_value=private):
                            if accepted:
                                receipt.trusted_parent(fd)
                            else:
                                with self.assertRaises(ValueError):
                                    receipt.trusted_parent(fd)
            attribute, acl = 'system.posix_acl_default', other_write_acl
            with patch.object(os, 'getxattr', getxattr):
                with self.assertRaises(ValueError), receipt.stage_output(parent / 'receipt'):
                    self.fail('Opened staging directory under a parent with default other write')
            self.assertEqual(list(parent.iterdir()), [])


class WaveformThresholdTests(unittest.TestCase):
    def test_edges_require_strict_crossing_in_both_directions(self):
        from checks.examples.waveforms import edges

        for values, expected in (
            ((0, .5, 0), ([], [])), ((1, .5, 1), ([], [])),
            ((.5, 1, .5), ([], [])), ((0, .5, 1), ([1], [])),
            ((1, .5, .5, 0), ([], [1])), ((0, 1, 0), ([.5], [1.5])),
        ):
            with self.subTest(values=values):
                rows = list(enumerate(values))
                self.assertEqual((edges(rows, 1, True), edges(rows, 1, False)), expected)

    def test_comparator_ramp_rejects_returns_to_midpoint(self):
        from checks.examples.waveforms import compare_ramp

        meta = dict(vdd_v=1., vin_v=.375, ramp_start_s=0, ramp_end_s=7, stop_s=8,
                    rail_fraction=.1, offset_limit_v=.125)
        for output, expected in (
            ((0, 0, .25, .5, .5, 1, 1, 1, 1), []),
            ((0, 0, .25, .5, 1, .5, 1, 1, 1), ['comparator_transition']),
            ((0, 0, .5, 0, .5, 1, 1, 1, 1), ['comparator_transition']),
        ):
            with self.subTest(output=output):
                rows = [(t, t/8, meta['vin_v'], value, 0) for t, value in enumerate(output)]
                measured, failed = compare_ramp(rows, meta)
                self.assertEqual(failed, expected)
                self.assertEqual(measured['delay_s'], None if expected else 0)
