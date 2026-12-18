# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Automatic collection during guarded ctypes class construction."""

import ctypes, gc, threading, traceback, unittest
from collections import ChainMap, defaultdict
from contextlib import contextmanager, nullcontext
from types import CellType
from unittest.mock import patch

from tools import adversarial_probe as probe


class _ItemNamespace:
    def __init__(self): self.data = {}
    def __getitem__(self, key): return self.data[key]
    def __setitem__(self, key, value): self.data[key] = value


class BuildClassTests(unittest.TestCase):
    modes = ("direct", "custom", "indirect")

    def setUp(self):
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)
        self.addCleanup(gc.set_threshold, *gc.get_threshold())
        gc.enable()
        self.base = ctypes._CFuncPtr

    @contextmanager
    def frequent_gc_scope(self):
        thresholds = gc.get_threshold()
        try:
            with probe._holdout_scope() as guard:
                gc.set_threshold(1, 1, 1)
                yield guard
        finally:
            gc.set_threshold(*thresholds)

    def outer_build(self, mode, callback):
        class Existing(self.base):
            _flags_ = 1
        class Meta(type(self.base)):
            def __new__(meta, name, bases, members):
                owner = super().__new__(meta, name, bases, members)
                callback(owner)
                return owner
        class Descriptor:
            def __set_name__(descriptor, owner, name):
                callback(owner)
        def build():
            if mode == "custom":
                class Outer(self.base, metaclass=Meta):
                    _flags_ = 1
                self.assertIs(type(Outer), Meta)
            else:
                parent = Existing if mode == "indirect" else self.base
                class Outer(parent):
                    _flags_ = 1
                    field = Descriptor()
                self.assertIs(Outer.__base__, parent)
            return Outer
        return build

    def test_nested_scan_registers_the_class_under_construction(self):
        def nested(owner):
            class Inner(self.base):
                _flags_ = 1
            self.assertIn(Inner, probe._NATIVE["saved"])
            self.assertIn(owner, probe._NATIVE["saved"])
            self.assertFalse(gc.isenabled())
            seen.append(owner)
        for mode in self.modes:
            build, seen = self.outer_build(mode, nested), []
            with self.subTest(mode=mode):
                with self.frequent_gc_scope() as guard:
                    outer = build()
                    self.assertEqual(seen, [outer])
                    self.assertFalse(guard["triggered"] or guard.get("deferred"))
                    self.assertTrue(gc.isenabled())
                    self.assertEqual(gc.get_threshold(), (1, 1, 1))
                self.assertIs(guard["triggered"], False)

    def test_inherited_metaclass_keeps_its_namespace_and_compiler_cell(self):
        class Members(dict): pass
        class Meta(type(self.base)):
            @classmethod
            def __prepare__(meta, name, bases, *, tag):
                return Members(tag=tag)
            def __new__(meta, name, bases, members, *, tag):
                self.assertIs(type(members), Members)
                owner = super().__new__(meta, name, bases, members)
                if tag == "outer":
                    class Inner(self.base): _flags_ = 1
                    self.assertIs(owner.identity(), owner)
                    self.assertIn(owner, probe._NATIVE["saved"])
                return owner
        class Existing(self.base, metaclass=Meta, tag="base"): _flags_ = 1
        with self.frequent_gc_scope() as guard:
            class Outer(Existing, tag="outer"):
                _flags_ = 1
                def identity(): return __class__
            self.assertIs(type(Outer), Meta)
            self.assertEqual(Outer.tag, "outer")
        self.assertIs(guard["triggered"], False)

    def test_plain_dict_namespace_keeps_the_compiler_cell(self):
        self.check_prepared_namespace(dict, lambda members: members)

    def test_mapping_only_namespace_keeps_the_compiler_cell_during_nested_scan(self):
        self.check_prepared_namespace(_ItemNamespace, lambda members: members.data)

    def test_chainmap_namespace_keeps_the_compiler_cell(self):
        self.check_prepared_namespace(lambda: ChainMap({}), dict)

    def test_namespace_with_disabled_membership_uses_item_access(self):
        class Members(_ItemNamespace):
            __contains__ = None
        self.check_prepared_namespace(Members, lambda members: members.data)

    def test_dict_namespace_with_separate_storage_keeps_the_compiler_cell(self):
        class Members(_ItemNamespace, dict): pass
        self.check_prepared_namespace(Members, lambda members: members.data)

    def test_dict_namespace_with_filtered_membership_keeps_the_compiler_cell(self):
        queries = []
        class Members(dict):
            def __contains__(namespace, key):
                queries.append(key)
                return key != "__classcell__" and super().__contains__(key)
        self.check_prepared_namespace(Members, dict.copy)
        self.assertNotIn("__classcell__", queries)

    def test_defaultdict_namespace_does_not_create_a_missing_class_cell(self):
        self.check_prepared_namespace(lambda: defaultdict(list, __name__=__name__), lambda members: members)

    def test_custom_namespace_checks_membership_before_reading_a_missing_class_cell(self):
        class Members:
            def __init__(namespace): namespace.data = defaultdict(list, __name__=__name__)
            def __contains__(namespace, key): return key in namespace.data
            def __getitem__(namespace, key): return namespace.data[key]
            def __setitem__(namespace, key, value): namespace.data[key] = value
        self.check_prepared_namespace(Members, lambda members: members.data)

    def check_prepared_namespace(self, prepare, as_dict):
        class Meta(type(self.base)):
            @classmethod
            def __prepare__(meta, name, bases): return prepared
            def __new__(meta, name, bases, members):
                self.assertIs(members, prepared)
                self.assertIsInstance(members["__classcell__"], CellType)
                owner = super().__new__(meta, name, bases, as_dict(members))
                class Inner(self.base): _flags_ = 1
                self.assertIn(owner, probe._NATIVE["saved"])
                return owner
        for enabled in (True, False):
            for compiler_cell in (True, False):
                with self.subTest(enabled=enabled, compiler_cell=compiler_cell):
                    prepared = prepare()
                    with self.frequent_gc_scope() as guard:
                        (gc.enable if enabled else gc.disable)()
                        if compiler_cell:
                            class Outer(self.base, metaclass=Meta):
                                _flags_ = 1
                                def identity(): return __class__
                            self.assertIs(Outer.identity(), Outer)
                        else:
                            class WithoutCell(self.base, metaclass=Meta): _flags_ = 1
                            self.assertIn(WithoutCell, probe._NATIVE["saved"])
                        self.assertIs(gc.isenabled(), enabled)
                        self.assertEqual(gc.get_threshold(), (1, 1, 1))
                        self.assertIs(guard["triggered"], False)
                    self.assertIs(guard["triggered"], False)

    def test_application_error_after_nested_scan_keeps_its_exception_chain(self):
        def nested(owner):
            class Inner(self.base): _flags_ = 1
            self.assertIn(owner, probe._NATIVE["saved"])
            try: raise cause
            except LookupError: raise failure from cause
        for mode in ("direct", "custom"):
            build = self.outer_build(mode, nested)
            for enabled in (True, False):
                with self.subTest(mode=mode, enabled=enabled):
                    failure, cause = ValueError("callback"), LookupError("original cause")
                    with self.frequent_gc_scope() as guard:
                        (gc.enable if enabled else gc.disable)()
                        try: build()
                        except ValueError as error:
                            self.assertIs(error, failure)
                            self.assertIs(error.__cause__, cause)
                            self.assertIs(error.__context__, cause)
                            self.assertIsNone(cause.__cause__)
                            self.assertIsNone(cause.__context__)
                            for exc in (error, cause):
                                for frame, _ in traceback.walk_tb(exc.__traceback__):
                                    self.assertNotEqual(frame.f_code.co_filename, probe.__file__)
                        else: self.fail("callback error was lost")
                        self.assertIs(gc.isenabled(), enabled)
                        self.assertEqual(gc.get_threshold(), (1, 1, 1))
                        self.assertFalse(guard["triggered"] or guard.get("deferred"))
                    self.assertIs(guard["triggered"], False)

    def test_metaclass_cannot_register_two_classes_with_one_cell(self):
        class Meta(type(self.base)):
            def __new__(meta, name, bases, members):
                owner = super().__new__(meta, name, bases, members)
                class Inner(self.base): _flags_ = 1
                self.assertIn(owner, probe._NATIVE["saved"])
                sibling = super().__new__(meta, name, bases, members)
                with self.assertRaises(PermissionError): probe._check_layouts()
                self.assertNotIn(sibling, probe._NATIVE["saved"])
                return owner
        with self.assertRaises(PermissionError), self.frequent_gc_scope() as guard:
            class Outer(self.base, metaclass=Meta): _flags_ = 1
        self.assertIs(guard["triggered"], True)
        self.assertTrue(gc.isenabled())

    def test_metaclass_must_return_the_owner_seen_by_the_nested_scan(self):
        class Existing(self.base): _flags_ = 1
        seen = []
        class Meta(type(self.base)):
            def __new__(meta, name, bases, members):
                owner = super().__new__(meta, name, bases, members)
                class Inner(self.base): _flags_ = 1
                self.assertIn(owner, probe._NATIVE["saved"])
                seen.append(owner)
                return Existing
        with self.assertRaises(PermissionError), self.frequent_gc_scope() as guard:
            class Outer(self.base, metaclass=Meta): _flags_ = 1
        self.assertEqual(len(seen), 1)
        self.assertIs(guard["triggered"], True)
        self.assertTrue(gc.isenabled())

    def test_nested_scan_refuses_independent_pointer_classes(self):
        class Hide(type(self.base)):
            def __subclasses__(cls): return []
        hidden = Hide("Hidden", (self.base,), {"_flags_": 1})
        def nested(owner):
            if sibling:
                other = type(owner.__name__, owner.__bases__, {"_flags_": 1})
            else:
                other = Hide("Deeper", (hidden,), {"_flags_": 1})
                self.assertNotIn(other, hidden.__subclasses__())
            with self.assertRaises(PermissionError):
                class Inner(self.base):
                    _flags_ = 1
            self.assertNotIn(other, probe._NATIVE["saved"])
            self.assertIs(guard["triggered"], True)
            refused.append(other)
        for mode in self.modes:
            build = self.outer_build(mode, nested)
            for sibling in (True, False):
                with self.subTest(mode=mode, sibling=sibling):
                    refused = []
                    with self.assertRaises(PermissionError), self.frequent_gc_scope() as guard:
                        build()
                    self.assertEqual(len(refused), 1)
                    self.assertTrue(gc.isenabled())

    def test_nested_builds_cannot_drop_forbidden_layouts(self):
        class Hide(type(ctypes.Structure)):
            def __subclasses__(cls): return []
        class Hidden(ctypes.Structure, metaclass=Hide):
            pass
        layouts = ((ctypes.Union, ctypes.c_void_p), (Hidden, ctypes.CFUNCTYPE(ctypes.c_int)))
        def nested(owner):
            class Inner(self.base):
                _flags_ = 1
            self.assertIn(owner, probe._NATIVE["saved"])
            type("Dropped", (layout,), {"_fields_": [("field", field)]})
            if collect:
                gc.collect()
                self.assertIs(guard["deferred"], True)
            dropped.append(layout)
        for mode in self.modes:
            build = self.outer_build(mode, nested)
            for layout, field in layouts:
                for collect in (True, False):
                    with self.subTest(mode=mode, layout=layout, collect=collect):
                        dropped = []
                        with self.assertRaises(PermissionError), self.frequent_gc_scope() as guard:
                            try: build()
                            finally: self.assertEqual(gc.get_threshold(), (1, 1, 1))
                        self.assertEqual(dropped, [layout])
                        self.assertIs(guard["triggered"], True)
                        self.assertTrue(gc.isenabled())

    def test_nested_builds_restore_entry_state_even_on_error(self):
        enable = gc.enable
        with probe._holdout_scope() as guard:
            gc.set_threshold(1, 1, 1)
            for enabled in (False, True):
                for fail in (False, True):
                    with self.subTest(enabled=enabled, fail=fail):
                        (gc.enable if enabled else gc.disable)()
                        with self.assertRaisesRegex(ValueError, "class body") if fail else nullcontext():
                            class Outer(self.base):
                                _flags_ = 1
                                class Inner(self.base):
                                    _flags_ = 1
                                    gc.enable()
                                self.assertFalse(gc.isenabled())
                                enable()
                                if fail: raise ValueError("class body")
                            self.assertIn(Outer, probe._NATIVE["saved"])
                        self.assertIs(gc.isenabled(), enabled)
                        self.assertEqual(gc.get_threshold(), (1, 1, 1))
        self.assertIs(guard["triggered"], False)

    def test_explicit_collection_still_checks_dropped_layouts_during_pause(self):
        union = ctypes.Union
        with self.assertRaises(PermissionError), probe._holdout_scope() as guard:
            gc.set_threshold(1, 1, 1)
            class Pointer(self.base):
                _flags_ = 1
                self.assertFalse(gc.isenabled())
                type("Dropped", (union,), {})
                gc.collect()
                self.assertIs(guard["deferred"], True)
        self.assertIs(guard["triggered"], True)
        self.assertTrue(gc.isenabled())

    def test_registration_checks_other_layouts_before_restoring_gc(self):
        union, check = ctypes.Union, probe._check_layouts
        class Meta(type(self.base)): pass
        for options in ({}, {"metaclass": Meta}):
            with self.subTest(options=options), self.assertRaises(PermissionError), probe._holdout_scope() as guard:
                gc.set_threshold(1, 1, 1)
                seen, marker = [], object()
                def inspect():
                    if any(vars(cls).get("mark") is marker for cls in probe._NATIVE["saved"]):
                        seen.append((gc.isenabled(), gc.get_threshold()[0]))
                    check()
                with patch.object(probe, "_check_layouts", inspect):
                    with self.assertRaises(PermissionError):
                        class Pending(self.base, **options):
                            _flags_, mark = 1, marker
                            layout = type("Forbidden", (union,), {})
                self.assertEqual(seen[0], (False, 0))
                self.assertIs(guard["triggered"], True)
                self.assertTrue(gc.isenabled())
                self.assertEqual(gc.get_threshold(), (1, 1, 1))

    def test_set_name_can_wait_for_an_overlapping_constructor(self):
        results, done = [], threading.Event()
        def construct():
            try: results.append(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))
            except BaseException as error: results.append(error)
            finally: done.set()
        thread = threading.Thread(target=construct)
        class Descriptor:
            def __set_name__(descriptor, owner, name):
                self.assertIs(owner.identity(), owner)
                thread.start()
                self.assertTrue(done.wait(5))
                self.assertFalse(gc.isenabled())
        with probe._holdout_scope() as guard:
            gc.set_threshold(1, 1, 1)
            try:
                class Pointer(self.base):
                    _flags_ = 1
                    field = Descriptor()
                    def identity(): return __class__
            finally:
                if thread.ident is not None: thread.join(10)
            self.assertFalse(thread.is_alive())
            if isinstance(results[0], BaseException): raise results[0]
            self.assertGreaterEqual(results[0], 0)
            self.assertIn(Pointer, probe._NATIVE["saved"])
            self.assertTrue(gc.isenabled())
        self.assertIs(guard["triggered"], False)

    def test_strict_scan_still_refuses_an_unregistered_sibling_during_set_name(self):
        class Descriptor:
            def __set_name__(descriptor, owner, name):
                sibling = type(owner.__name__, (self.base,), {"_flags_": 1})
                with self.assertRaises(PermissionError): probe._check_layouts()
                self.assertNotIn(sibling, probe._NATIVE["saved"])
                self.assertIs(guard["triggered"], True)
        with self.assertRaises(PermissionError), probe._holdout_scope() as guard:
            gc.set_threshold(1, 1, 1)
            class Pointer(self.base):
                _flags_ = 1
                field = Descriptor()
        self.assertTrue(gc.isenabled())

    def test_metaclass_cannot_restart_collection_before_registration(self):
        enable = gc.enable
        class Meta(type(self.base)):
            def __new__(meta, *args):
                cls = super().__new__(meta, *args)
                gc.enable()
                self.assertFalse(gc.isenabled())
                enable()  # A reference captured before the scope.
                return cls
        with probe._holdout_scope() as guard:
            gc.set_threshold(1, 1, 1)
            class Pointer(self.base, metaclass=Meta): _flags_ = 1
            self.assertIn(Pointer, probe._NATIVE["saved"])
            self.assertEqual(gc.get_threshold(), (1, 1, 1))
            self.assertTrue(gc.isenabled())
        self.assertIs(guard["triggered"], False)

    def test_restore_does_not_call_a_replaced_module_attribute(self):
        with probe._holdout_scope() as guard, patch.object(gc, "enable", lambda: self.fail("replacement called")):
            class Pointer(self.base): _flags_ = 1
            self.assertTrue(gc.isenabled())
        self.assertIs(guard["triggered"], False)

    def test_overlapping_cdll_constructors_restore_only_after_both_finish(self):
        first, second, release = threading.Event(), threading.Event(), threading.Event()
        results = []
        class Library(ctypes.CDLL):
            @property
            def _func_restype_(lib):  # Evaluated in the private _FuncPtr class body.
                if threading.current_thread() is thread:
                    second.set()
                    self.assertTrue(release.wait(10))
                else:
                    first.set()
                    self.assertTrue(second.wait(10))
                return ctypes.c_int
        def construct():
            try:
                self.assertTrue(first.wait(10))
                results.append(Library(None).prctl(3, 0, 0, 0, 0))
            except BaseException as error: results.append(error)
        thread = threading.Thread(target=construct)
        with probe._holdout_scope() as guard:
            gc.set_threshold(1, 1, 1)
            thread.start()
            try:
                self.assertGreaterEqual(Library(None).prctl(3, 0, 0, 0, 0), 0)
                self.assertFalse(gc.isenabled())
            finally:
                release.set()
                thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(results), 1)
            if isinstance(results[0], BaseException): raise results[0]
            self.assertGreaterEqual(results[0], 0)
            self.assertTrue(gc.isenabled())
        self.assertIs(guard["triggered"], False)

    def test_only_python_resolves_ordinary_base_providers(self):
        class Provider:
            @property
            def __class__(obj):
                if spoof: return type
                raise AssertionError("unexpected __class__ lookup")
            def __mro_entries__(obj, bases):
                seen.append(bases)
                return (object,)
        with probe._holdout_scope() as guard:
            for spoof in (False, True):
                with self.subTest(spoof=spoof):
                    provider, seen = Provider(), []
                    class Ordinary(provider): self.assertTrue(gc.isenabled())
                    self.assertEqual((Ordinary.__bases__, seen), ((object,), [(provider,)]))
                    self.assertIs(Ordinary.__orig_bases__[0], provider)
                    class Result(metaclass=lambda *args: provider): pass
                    self.assertIs(Result, provider)
        self.assertIs(guard["triggered"], False)
