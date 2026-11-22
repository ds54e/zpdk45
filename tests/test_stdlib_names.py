# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Imported generator filenames must not hide standard-library modules."""
from pathlib import Path
import sys
import sysconfig
import pkgutil
from unittest.mock import patch
import unittest

ROOT = Path(__file__).resolve().parents[1]


def collisions(paths, names):
    found = []
    for path in paths:
        path = Path(path)
        if path.suffix != '.py':
            continue
        name = path.parent.name if path.name == '__init__.py' else path.stem
        if name in names:
            found.append(path.as_posix())
    return sorted(found)


def stdlib_names():
    """Inventory the pinned Python's stdlib, excluding third-party directories."""
    directories = [Path(sysconfig.get_path('stdlib')),
                   Path(sysconfig.get_config_var('DESTSHARED'))]
    if not all(path.is_dir() for path in directories):
        raise RuntimeError('Standard-library inventory unavailable')
    names = set(sys.builtin_module_names)
    names.update(module.name for module in pkgutil.iter_modules(list(map(str,directories))))
    if not {'json','operator','statistics'} <= names:
        raise RuntimeError('Incomplete standard-library inventory')
    return names


class StdlibNamesTests(unittest.TestCase):
    def test_imported_module_names(self):
        paths = [p.relative_to(ROOT) for folder in ('generators/digital','checks/cells','checks/techlef')
                 for p in (ROOT/folder).rglob('*.py')]
        self.assertTrue(paths)
        self.assertTrue({'json','operator','statistics'} <= stdlib_names())
        self.assertEqual(collisions(paths,stdlib_names()),[])

    def test_module_and_package_controls(self):
        paths = ['generators/json.py','checks/operator/__init__.py',
                 'generators/gds.py','tests/test_json.py','json.py.txt']
        self.assertEqual(collisions(paths,stdlib_names()),
                         ['checks/operator/__init__.py','generators/json.py'])

    def test_missing_inventory_is_an_error(self):
        with patch.object(Path, 'is_dir', return_value=False):
            with self.assertRaises(RuntimeError):stdlib_names()
