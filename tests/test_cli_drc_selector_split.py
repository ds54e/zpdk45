# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the inventory and receipts of the split CLI DRC catalog verification."""
import sys
import unittest
from unittest.mock import patch

from tests import test_mutation_matrix_and_fuzzer as catalog

MODULE = 'tests.test_cli_drc'
CLI_CLASS = f'{MODULE}.CLITest'


def _expected_units():
    from tests import test_cli_drc

    load = unittest.TestLoader().loadTestsFromTestCase
    cli_ids = [test.id() for test in load(test_cli_drc.CLITest)]
    live_ids = [test.id() for test in load(test_cli_drc.LiveDRCRegressionTest)]
    return {CLI_CLASS: cli_ids, **{test_id: [test_id] for test_id in live_ids}}


def _surviving_results(units):
    return {selector: ('survived', None, 0, test_ids) for selector, test_ids in units.items()}


class CLIDRCSelectorSplitTests(unittest.TestCase):
    def _check_results(self, results):
        case = catalog.MutationCatalogTests()
        with (patch.object(catalog.matrix, '_snapshot'),
              patch.object(catalog.matrix, '_check_nominal', return_value=results) as check_nominal):
            case._check_catalog_selectors([MODULE])
        self.assertEqual(check_nominal.call_args.args[2], list(results))

    def test_static_coverage_with_and_without_runner_path(self):
        tests_path = str(catalog.ROOT / 'tests')
        default_path = [entry for entry in sys.path if entry != tests_path]
        for prepend in (False, True):
            path = [tests_path, *default_path] if prepend else default_path
            with self.subTest(prepend=prepend), patch.object(sys, 'path', path):
                selectors, discovered = catalog.MutationCatalogTests._split_cli_drc_selectors()
                units = _expected_units()
                self.assertEqual(len(units), 24)
                self.assertEqual(len(units[CLI_CLASS]), 30)
                self.assertEqual(selectors, list(units))
                self.assertNotIn(MODULE, selectors)
                self.assertEqual(len(discovered), 53)
                self.assertEqual(discovered, sorted(test_id for ids in units.values() for test_id in ids))
                load = unittest.TestLoader().loadTestsFromName
                self.assertCountEqual([test.id() for selector in selectors for test in load(selector)], discovered)

    def test_expansion_preserves_other_verifications_in_order(self):
        case = catalog.MutationCatalogTests
        before, after = 'tests.test_cli_lvs', 'tests.test_io_pex'
        expanded, expectations = case._expand_catalog_verifications((before, MODULE, after))
        units = _expected_units()
        discovered = sorted(test_id for ids in units.values() for test_id in ids)
        self.assertEqual(expanded, [before, *units, after])
        self.assertEqual(expectations, {MODULE: (list(units), discovered)})
        self.assertEqual(case._expand_catalog_verifications((before, after)), ([before, after], {}))

    def test_shard_coverage_and_dropped_verification_control(self):
        from tests import test_fast_gates_parity

        catalog.MutationCatalogTests('test_catalog_selector_shards_cover_all_unique_verifications').debug()
        test_fast_gates_parity.SplitTests('test_shard_coverage_check_catches_one_dropped_verification').debug()

    def test_accepts_complete_execution_receipts(self):
        self._check_results(_surviving_results(_expected_units()))

    def test_rejects_error_or_detection_from_any_unit(self):
        units = _expected_units()
        for selector, ids in units.items():
            for status, executed in (('error', None), ('detected', ids)):
                with self.subTest(selector=selector, status=status), self.assertRaisesRegex(AssertionError, status):
                    results = _surviving_results(units)
                    results[selector] = (status, None, None, executed)
                    self._check_results(results)

    def test_rejects_each_missing_test_id_even_when_all_units_survive(self):
        units = _expected_units()
        for selector, ids in units.items():
            for missing in ids:
                with self.subTest(missing=missing), self.assertRaisesRegex(AssertionError, 'discovered inventory'):
                    results = _surviving_results(units)
                    results[selector] = ('survived', None, 0, [test_id for test_id in ids if test_id != missing])
                    self._check_results(results)

    def test_rejects_duplicate_execution_across_units(self):
        units = _expected_units()
        live_selector = next(selector for selector in units if selector != CLI_CLASS)
        results = _surviving_results(units)
        results[live_selector] = ('survived', None, 0, [live_selector, units[CLI_CLASS][0]])
        with self.assertRaisesRegex(AssertionError, 'duplicate executed test IDs'):
            self._check_results(results)

    def test_discovers_future_test_class_and_runs_each_method_separately(self):
        def exercise(self):
            pass

        extra = type('ExtraDRCTest', (unittest.TestCase,), {
            '__module__': MODULE, 'test_first': exercise, 'test_second': exercise,
        })
        loader = unittest.TestLoader()
        load_name = loader.loadTestsFromName
        extra_suite = loader.loadTestsFromTestCase(extra)
        extra_cases = {test.id(): test for test in extra_suite}
        units = _expected_units()
        units.update({test_id: [test_id] for test_id in extra_cases})
        units = dict(sorted(units.items()))

        def load(name):
            if name == MODULE:
                return unittest.TestSuite([load_name(name), extra_suite])
            if name in extra_cases:
                return unittest.TestSuite([extra_cases[name]])
            return load_name(name)

        with patch.object(unittest.TestLoader, 'loadTestsFromName', side_effect=load):
            selectors, discovered = catalog.MutationCatalogTests._split_cli_drc_selectors()
            self.assertEqual(selectors, list(units))
            self.assertEqual(discovered, sorted(test_id for ids in units.values() for test_id in ids))
            self._check_results(_surviving_results(units))

    def test_rejects_empty_duplicate_or_failed_discovery(self):
        load = unittest.TestLoader().loadTestsFromName
        cli_suite = load(CLI_CLASS)
        bad_suites = {
            'empty': unittest.TestSuite(),
            'duplicate': unittest.TestSuite([cli_suite, cli_suite]),
            'failed': unittest.TestSuite([cli_suite, load(f'{MODULE}.UnknownTestCase')]),
        }
        for reason, suite in bad_suites.items():
            with (self.subTest(reason=reason),
                  patch.object(unittest.TestLoader, 'loadTestsFromName', return_value=suite),
                  self.assertRaisesRegex(ValueError, reason)):
                catalog.MutationCatalogTests._split_cli_drc_selectors()

    def test_rejects_incomplete_or_duplicate_reloaded_inventory(self):
        load = unittest.TestLoader().loadTestsFromName
        cli_tests = list(load(CLI_CLASS))
        for tests in (cli_tests[1:], [*cli_tests, cli_tests[0]]):
            with (self.subTest(reloaded_count=len(tests)),
                  patch.object(unittest.TestLoader, 'loadTestsFromName',
                               side_effect=lambda name: unittest.TestSuite(tests) if name == CLI_CLASS else load(name)),
                  self.assertRaisesRegex(ValueError, 'do not match the test inventory')):
                catalog.MutationCatalogTests._split_cli_drc_selectors()
