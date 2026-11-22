# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualification staleness and corruption controls; no long sweep in tests."""
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.pex.qualification import canonical, load_record
from examples.analog.sim.netlist import NAMES
from generators.pex.coefficients import identities


class QualificationTests(unittest.TestCase):
    def test_committed_record_matches_every_input_and_full_inventory(self):
        document=load_record()
        self.assertEqual(document['summary']['flanked_cases'],10152)
        self.assertEqual(len(document['arrays']),20)
        self.assertEqual(len(document['extrapolation']),24)
        self.assertTrue(document['passed'])
        self.assertEqual(document['input_sha256'],identities())
        analog=document['analog']
        self.assertIn(analog['jobs'], range(1,7))
        self.assertEqual([row['name'] for row in analog['cli']], list(NAMES))
        for row in analog['cli']:
            self.assertGreater(row['section_solves'],0)
            self.assertGreater(row['solve_seconds'],0)
            self.assertGreater(row['wall_seconds'],row['solve_seconds'])

    def test_stale_solver_coefficient_and_technology_each_refuse(self):
        for name in identities():
            changed={**identities(),name:'changed'}
            with self.subTest(input=name),patch('checks.pex.qualification.identities',return_value=changed):
                with self.assertRaisesRegex(ValueError,'regenerate with'):
                    load_record()

    def test_corrupt_and_failed_records_refuse(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'record.json.gz'
            for contents in (b'bad gzip',gzip.compress(b'{}')):
                path.write_bytes(contents)
                with self.assertRaises(ValueError):load_record(path)
            document=load_record()
            document['passed']=False
            document['content_sha256']=hashlib.sha256(canonical(document)).hexdigest()
            path.write_bytes(gzip.compress(canonical(document)))
            with self.assertRaises(ValueError):load_record(path)
            document['passed']=True  # A mutation without updating its digest.
            path.write_bytes(gzip.compress(canonical(document)))
            with self.assertRaises(ValueError):load_record(path)
