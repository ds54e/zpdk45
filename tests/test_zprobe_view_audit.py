# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check view receipt provenance, privacy and matrix scoring."""
from contextlib import chdir
from dataclasses import replace
import json
from unittest.mock import patch

from generators.zprobe import stage1_matrix as matrix, view_audit
from tests.test_view_audit_alien_pdk import DIALECT, views
from tests.test_zprobe_cli import Scratch, run
from tests.test_zprobe_stage1_matrix import receipts


class ViewAuditReceipt(Scratch):
    def test_measured_view_receipt_and_digest(self):
        audit, scan = view_audit.audit_directory, matrix.scan_cleanroom_hygiene
        folder = self.root / 'views'
        (nested := folder / 'zone-b').mkdir(parents=True)
        for name, body in reversed(list(views().items())):
            (nested / name).write_bytes(body if isinstance(body, bytes) else body.encode())
        self.write('views/zone-b/dialect.json', '{')
        with chdir(folder):
            invalid = audit('.', dialect='zone-b/dialect.json')
        self.assertEqual((invalid['verdict'], scan(invalid), 'dialect: invalid JSON' in invalid['summary']), ('UNSUPPORTED', 0, True))
        receipt, dialect = audit(folder, dialect=DIALECT), view_audit.dialect_from_json(DIALECT)
        digest = receipt['input_sha256']
        self.assertRegex(digest, r'^[0-9a-f]{64}$')
        self.assertEqual((receipt['producer'], receipt['mode'], receipt['dialect_id']), ('view-audit', 'measurement', 'external'))
        self.assertEqual((receipt['verdict'], scan(receipt)), ('PASS', 0))
        inputs = receipts('external', digest, sample_count=1) | {'view-audit': receipt}
        score = matrix.score_dialect_matrix('external', inputs, stage='stage2_external', expected_input_sha256=digest)
        self.assertEqual((score['verdict'], score['probe_verdicts'], score['probe_input_sha256']),
                         ('PASS', dict.fromkeys(inputs, 'PASS'), dict.fromkeys(inputs, digest)))
        synthetic = matrix.score_dialect_matrix('external', inputs | {'view-audit': dict(receipt, sha256='0' * 64)})
        self.assertEqual((synthetic['verdict'], synthetic['probe_verdicts']), ('FAIL', dict.fromkeys(inputs, 'PASS') | {'view-audit': 'FAIL'}))
        changed = audit(folder, dialect=dict(DIALECT, require_timing_reference=True), dialect_id='named')
        self.assertEqual((changed['dialect_id'], changed['verdict'], changed['input_sha256'] == digest), ('named', 'INCONCLUSIVE', False))
        self.assertNotIn(audit(nested, dialect=dialect)['input_sha256'], (None, digest))
        folder = folder.rename(self.root / 'private customer folder')
        nested, output = folder / nested.name, self.root / 'sealed' / 'receipt.json'
        refused = audit(folder, dialect=dialect, dialect_id=str(folder), out=output)
        self.assertEqual((refused['verdict'], refused['dialect_id'], folder.name in output.read_text()), ('UNSUPPORTED', None, False))
        dialect_file = self.write(str((nested / 'dialect.json').relative_to(self.root)), DIALECT)
        argv = ('view-audit', '--dir', folder, '--dialect', dialect_file)
        code, raw, error = run(*argv)
        self.assertEqual((code, json.loads(raw), str(self.root) in raw), (0, receipt, False), error)
        self.assertEqual(run('validate-receipt', self.write('receipt.json', receipt))[0], 0)
        (link := folder / 'private link').symlink_to(nested / 'a.lib')
        code, raw, error = run(*argv)
        self.assertEqual((code, json.loads(raw)['verdict'], folder.name in raw, link.name in raw), (2, 'UNSUPPORTED', False, False), error)
        link.unlink()
        link.mkdir()
        swapped = replace(dialect, polarity_fn=lambda model: {'n': 'p', 'p': 'n'}[dialect.polarity(model)])
        for path, definition in ((folder / 'missing', None), (link, dialect), (folder, swapped)):
            refused = audit(path, dialect=definition)
            self.assertEqual((refused['verdict'], refused['input_sha256'], str(self.root) in refused['summary']),
                             ('UNSUPPORTED', None, False))
        (nested / 'ignored.txt').write_text('Ignored.')
        for definition in (dialect_file, dialect):
            self.assertEqual(audit(folder, dialect=definition), receipt)
        load_views, source = view_audit._audit.load_views, nested / 'a.v'
        def mutate_and_load(snapshot, **kwargs):
            source.write_bytes(source.read_bytes() + b'// extra bytes\n')
            return load_views(snapshot, **kwargs)
        with patch.object(view_audit._audit, 'load_views', side_effect=mutate_and_load):
            self.assertEqual(audit(folder, dialect=DIALECT), receipt)
        self.assertNotIn(audit(folder, dialect=DIALECT)['input_sha256'], (None, digest))
        library = nested / 'a.lib'
        library.write_text(library.read_text().replace('delay_model : table_lookup', f'delay_model : "{link}"'))
        dirty = audit(folder, dialect=dialect)
        self.assertEqual((dirty['verdict'], folder.name in json.dumps(dirty), scan(dirty)), ('FAIL', False, 0))
