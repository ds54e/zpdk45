# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""A holdout scope cannot be left through the collector or through ctypes layouts made and dropped inside it."""

from collections import UserList
from contextlib import closing, contextmanager, nullcontext, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import _ctypes, _imp, _io, _pickle, _pyio, _socket, builtins, ctypes, errno, fcntl, gc, importlib, io, mmap, os, pickle
import logging, socket, struct, subprocess, sys, termios, threading, time, traceback, types, unittest, warnings, weakref

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from tools import adversarial_probe as probe

AT_FDCWD = -100

def noop_hook(phase, info): return None

class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        with probe._holdout_scope(): pass  # The first scope creates the renameat2 handle and the stand-ins.
    def layout(self, base, field, name="TmpLayout"):
        return type(name, (base,), {"_fields_": [("i", ctypes.c_uint64), ("p", field)]})
    def drop(self, base, field, deferred=None):
        """Make a layout, forget it and collect; check that it is gone. base is a real ctypes base captured before the
        scope. deferred, when given, is what the scope state must hold now, before the scope exit looks at anything."""
        made = self.layout(base, field)
        ref = weakref.ref(made)
        del made
        gc.collect()
        self.assertIsNone(ref())
        self.assertNotIn("TmpLayout", [cls.__name__ for cls in type.__subclasses__(base)])
        if deferred is not None: self.assertIs(bool(probe._AUDIT_STATE.get("deferred")), deferred)
    def hooks(self): return [hook for hook in gc.callbacks if hook is probe._gc_layout_check]
    def refused(self, attempt, guard):
        """The attempt raises PermissionError and marks the scope, for good: no entry of the state lowers it."""
        self.assertRaises(PermissionError, attempt)
        self.assertIs(guard["triggered"], True)

class IsolationTests(ScopeTests):
    def test_logging_preserves_caller_and_stack_without_permitting_frame_access(self):
        original, output, logger = logging.Logger.findCaller, io.StringIO(), logging.Logger("probe")
        handler = logging.StreamHandler(output)
        handler.setFormatter(logging.Formatter("%(funcName)s:%(message)s"))
        logger.addHandler(handler)
        def emit(): return logger.warning("hello", stack_info=True) or 0
        events = []
        def observe(event, args):
            if events is None: return
            if event == "sys._getframe": events.append(event)
            for obj in args:
                if type(obj) in (types.FrameType, types.TracebackType): events.append(obj)
        sys.addaudithook(observe)
        sys._getframe()
        self.assertIn("sys._getframe", events)
        events = None
        def check(run):
            nonlocal events
            start, events = output.tell(), []
            try: outcome = run()
            finally: objects, events = events, None
            self.assertNotIn("sys._getframe", objects)
            frames = [obj for obj in objects if isinstance(obj, types.FrameType)]
            traces = [obj for obj in objects if isinstance(obj, types.TracebackType)]
            self.assertTrue(frames and traces)
            private = {"_AUDIT_STATE", "_NATIVE", "_reject_holdout"}
            frames.extend(tb.tb_frame for tb in traces)
            self.assertEqual([f.f_code.co_name for f in frames if private.intersection(f.f_globals)], [])
            self.assertTrue(any(tb.tb_frame.f_globals == {} for tb in traces))
            text = output.getvalue()[start:]
            self.assertIn("emit:hello\nStack (most recent call last):", text)
            self.assertIn("in emit", text)
            self.assertNotIn(probe.__file__, text)
            return outcome
        with probe._holdout_scope() as guard:
            check(emit)
            self.assertEqual(logger.findCaller.__globals__, {})
            self.assertFalse(guard["triggered"])
            self.refused(sys._getframe, guard)
        with patch.object(probe, "_CASES", (probe.Case("logging", "stack", 0, emit),)):
            self.assertEqual(check(lambda: probe._run_case(0)), ("pass", None))
        self.assertIs(logging.Logger.findCaller, original)
    def test_scoped_audit_hook_registration_is_refused(self):
        register, seen = sys.addaudithook, []
        with probe._holdout_scope() as guard: self.refused(lambda: sys.addaudithook(noop_hook), guard)
        with probe._holdout_scope() as guard:  # CPython silently drops registration on a RuntimeError from a hook.
            register(lambda event, args: seen.append(event) if event == "probe.marker" else None)
            sys.audit("probe.marker")
        self.assertEqual((guard["triggered"], seen), (True, []))
        self.assertIs(sys.addaudithook, register)
    def test_host_find_caller_before_probe_import(self):
        subprocess.run([sys.executable, "-E", "-B", "-c", """
import logging
caller = ("host.py", 42, "emit", "stack")
def custom(self, stack_info=False, stacklevel=1): return caller
logging.Logger.findCaller = custom
from tools import adversarial_probe as probe
def check(): assert logging.Logger.findCaller is custom and logging.Logger("host").findCaller() is caller
with probe._holdout_scope() as guard: check()
check()
assert not guard["triggered"]
"""], cwd=ROOT, check=True, timeout=30)
    def test_host_find_caller_closure_survives_scope(self):
        caller = ("host.py", 42, "emit", None)
        def custom(self, stack_info=False, stacklevel=1): return caller
        with patch.object(logging.Logger, "findCaller", custom):
            with probe._holdout_scope() as guard:
                self.assertIs(logging.Logger.findCaller, custom)
                self.assertIs(logging.Logger("host").findCaller(), caller)
            self.assertIs(logging.Logger.findCaller, custom)
            self.assertIs(logging.Logger("host").findCaller(), caller)
            self.assertFalse(guard["triggered"])
    def test_wrapper_type_error_has_no_probe_frames(self):
        with self.assertRaises(TypeError) as original: memoryview(object())
        with probe._holdout_scope() as guard:
            try: memoryview(object())
            except TypeError as error:
                self.assertEqual((type(error), str(error)), (TypeError, str(original.exception)))
                frames = [f.f_code for f, _ in traceback.walk_tb(error.__traceback__)]
                self.assertEqual([f.co_name for f in frames if f.co_filename == probe.__file__], [])
            else: self.fail("memoryview accepted an object without a buffer")
        self.assertFalse(guard["triggered"])
    def test_repeated_errcheck_failure_retains_only_the_unrestored_pointer(self):
        function, swapped = ctypes.CDLL(None).getpid, probe._NATIVE["swapped"]
        stub = probe._native_address(probe._NATIVE["stub"])
        for point in ("_set_errcheck", "_set_native_address"):
            with self.subTest(point=point):
                write, faults = getattr(probe, point), [InterruptedError("retry"), InterruptedError("first")]
                def interrupt(pointer, value):
                    if pointer is function and faults and not probe._NATIVE["depth"]: raise faults.pop()
                    write(pointer, value)
                try:
                    with patch.object(probe, point, interrupt), self.assertRaisesRegex(InterruptedError, "retry"):
                        with probe._holdout_scope(): entries = swapped.copy()
                    self.assertEqual(faults, [])
                    self.assertEqual(swapped, [entry for entry in entries if entry[0] is function])
                    for pointer, address, errcheck, _ in entries:
                        if pointer is function:
                            if point == "_set_errcheck": errcheck = probe._blocked_native_errcheck
                            else: address = stub
                        self.assertEqual(probe._native_address(pointer), address)
                        self.assertIs(ctypes._CFuncPtr.errcheck.__get__(pointer), errcheck)
                    swap, pending = probe._swap_native_pointers, []
                    def snapshot():
                        pending.extend(swapped)
                        swap()
                    with patch.object(probe, "_swap_native_pointers", snapshot), probe._holdout_scope() as guard: pass
                    self.assertEqual((pending, guard["triggered"]), ([], False))
                    self.assertEqual((swapped, function.errcheck, function()), ([], None, os.getpid()))
                finally: probe._restore_native_guards()
    def test_subclasses_are_refused_only_in_scope(self):
        def subclass(base):
            class Derived(base): _flags_, _restype_ = 1, ctypes.c_int
            return Derived
        for module, name in ((struct, "Struct"), (io, "BytesIO"), (io, "BufferedReader"), (io, "BufferedWriter"),
                             (ctypes, "_CFuncPtr")):
            for make in (subclass, lambda base: type("Derived", (base,), dict(_flags_=1, _restype_=ctypes.c_int))):
                with self.subTest(name=name, make=make):
                    base = getattr(module, name)
                    with probe._holdout_scope() as guard:
                        self.assertRaises(probe.HoldoutGuardError, make, getattr(module, name))
                    self.assertIs(guard["triggered"], True)
                    self.assertIs(getattr(module, name), base)
                    self.assertTrue(issubclass(make(base), base))
    def test_pointer_factories_and_frame_access_are_refused_only_in_scope(self):
        value = ctypes.c_int(7)
        for module, name, args in ((sys, "_getframe", ()), (ctypes, "CFUNCTYPE", (ctypes.c_int,)),
                                   (ctypes, "POINTER", (ctypes.c_int,)), (ctypes, "pointer", (value,)),
                                   (ctypes, "byref", (value,)), (ctypes, "py_object", (value,))):
            with self.subTest(name=name):
                original = getattr(module, name)
                with probe._holdout_scope() as guard:
                    self.assertRaises(probe.HoldoutGuardError, getattr(module, name), *args)
                self.assertIs(guard["triggered"], True)
                self.assertIs(getattr(module, name), original)
                self.assertIsNotNone(original(*args))
    def test_ctypes_reexports_follow_the_outer_scope(self):
        names = ("addressof", "CFUNCTYPE", "POINTER", "pointer", "byref", "py_object")
        aliases = types.ModuleType("probe_reexports")
        original = {name: getattr(ctypes, name) for name in names}
        vars(aliases).update(original, renamed=ctypes.POINTER)
        with patch.dict(sys.modules, {aliases.__name__: aliases}):
            with probe._holdout_scope() as guard:
                for module in (ctypes._endian, aliases):
                    for name in names: self.assertIs(getattr(module, name), probe._blocked_call)
                self.assertFalse(guard["triggered"])
                with probe._holdout_scope(): self.assertIs(aliases.renamed, probe._blocked_call)
                self.assertIs(aliases.renamed, probe._blocked_call)
            for module in (ctypes, ctypes._endian, aliases):
                for name in names: self.assertIs(getattr(module, name), original[name])
            self.assertIs(aliases.renamed, original["POINTER"])
    def test_native_wrappers_have_empty_globals(self):
        fixture = {"marker": "synthetic fixture"}
        exec("def implementation(): return marker", fixture)
        wrapped = probe._isolated(fixture["implementation"])
        with probe._holdout_scope() as guard:
            self.assertEqual(wrapped(), fixture["marker"])
            wrappers = (wrapped, builtins.__build_class__, memoryview.__new__, gc.get_objects, gc.get_referrers,
                        ctypes.addressof, ctypes.CFUNCTYPE, ctypes.POINTER, ctypes.pointer, ctypes.byref,
                        ctypes.py_object, ctypes.CDLL.__init__, ctypes.CDLL.__getattribute__, ctypes.CDLL.__getitem__,
                        sys.meta_path[0].find_spec, _imp.create_builtin, importlib.util.spec_from_file_location,
                        importlib.machinery.ExtensionFileLoader.create_module, ctypes.CDLL(None).prctl)
            exposed = [f.__name__ for f in wrappers if getattr(f, "__globals__", None) != {}]
            for f in wrappers:
                for cell in f.__closure__ or ():
                    self.assertNotIsInstance(cell.cell_contents, types.FunctionType, f.__name__)
        self.assertEqual((exposed, guard["triggered"]), ([], False))
    def test_unexpected_exit_check_failure_restores_native_guards(self):
        native, function = probe._NATIVE, ctypes.CDLL(None).getpid
        saved = dict(vars(type(function)))
        for point, fault in (("_check_scope_exit", RuntimeError("exit check")), ("_check_scope_exit", BaseException()),
                             ("_set_native_address", BaseException()), ("_set_errcheck", BaseException())):
            original, pending = getattr(probe, point), True
            def interrupt(*args):
                nonlocal pending
                if pending and (not args or (not native["depth"] and args[0] is function)):
                    pending = False
                    raise fault
                return original(*args)
            with self.subTest(point=point), patch.object(probe, point, interrupt):
                with self.assertRaises(BaseException) as caught, probe._holdout_scope():
                    self.assertTrue(native["saved"] and native["swapped"] and self.hooks())
                    if point == "_check_scope_exit": raise ValueError("exercise cleanup on exceptional exit")
                self.assertIs(caught.exception, fault)
                self.assertEqual((native["depth"], self.hooks(), native["fields"], native["saved"], native["swapped"]),
                                 (0, [], None, {}, []))
                self.assertEqual((vars(type(function)), function()), (saved, os.getpid()))

class CollectorTests(ScopeTests):
    def test_collector_enumeration_is_refused_in_a_scope_and_works_after_it(self):
        for index, attempt in enumerate((lambda: gc.get_objects(), lambda: gc.get_referrers(self.root),
                                         lambda: gc.get_referrers())):
            with self.subTest(attempt=index), self.assertRaises(probe.HoldoutGuardError):
                with probe._holdout_scope() as guard: attempt()
            self.assertIs(guard["triggered"], True)
        self.assertEqual((type(gc.get_objects()), type(gc.get_referrers(self.root))), (list, list))
    def test_a_scope_that_replaces_the_collector_statistics_is_still_counted(self):
        fake = lambda: [{"collections": 0}] * 3
        with patch.object(gc, "get_stats", fake):  # Stays in place through the exit, which must not read it.
            with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
                gc.callbacks.remove(probe._gc_layout_check)
                gc.collect()
                gc.callbacks.append(probe._gc_layout_check)
        self.assertIs(guard["triggered"], True)

class RenameHandleTests(ScopeTests):
    def files(self, name="moved"):
        source, target = self.root / (name + "-source.txt"), self.root / (name + "-target.txt")
        source.write_text("payload")
        return source, target, os.fsencode(source), os.fsencode(target)
    def test_renameat2_handle_captured_before_a_scope_reaches_only_the_stub(self):
        saved, call, address = probe._NATIVE["rename"], ctypes._CFuncPtr.__call__, probe._native_address
        blocked, real, stub = probe._blocked_native_errcheck, probe._NATIVE["rename_addr"], None
        source, target, old, new = self.files()
        with self.assertRaises(PermissionError), probe._holdout_scope() as guard:
            stub = address(probe._NATIVE["stub"])
            self.assertEqual((address(saved), saved.errcheck), (stub, blocked))
            call(saved, AT_FDCWD, old, AT_FDCWD, new, 0)  # The stub, then the errcheck that refuses.
        self.assertIs(guard["triggered"], True)
        self.assertEqual((source.exists(), target.exists()), (True, False))  # The OS rename did not run.
        self.assertEqual((address(saved), saved.errcheck), (real, None))
        move = lambda *args: ctypes.CDLL(None, use_errno=True).renameat2(*args)
        with probe._holdout_scope() as guard:  # Both names are checked, then the address is lent for one call.
            self.assertEqual(move(AT_FDCWD, old, AT_FDCWD, new, 0), 0)
            self.assertEqual((address(saved), saved.errcheck, source.exists()), (stub, blocked, False))
            os.replace(target, source)
            with self.assertRaises(PermissionError):
                move(AT_FDCWD, old, AT_FDCWD, b"models/fit/x", 0)  # Refused before the lent call.
            self.assertEqual((address(saved), saved.errcheck, source.exists()), (stub, blocked, True))
        self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:
            os.replace(source, target)
            self.assertEqual((address(saved), saved.errcheck, target.exists()), (stub, blocked, True))
        self.assertEqual((guard["triggered"], address(saved)), (False, real))
        self.assertEqual(call(saved, AT_FDCWD, new, AT_FDCWD, old, 0), 0)  # Outside a scope the real function runs.
    def test_two_threads_renaming_at_once_leave_the_handle_stubbed(self):
        saved, call, address = probe._NATIVE["rename"], ctypes._CFuncPtr.__call__, probe._native_address
        pairs = [self.files("thread-a")[2:], self.files("thread-b")[2:]]
        files = [self.files("direct")]
        errors, barrier = [], threading.Barrier(2)
        def work(first, second):
            try:
                barrier.wait(10)
                for _ in range(200):
                    for old, new in ((first, second), (second, first)):
                        self.assertEqual(library.renameat2(AT_FDCWD, old, AT_FDCWD, new, 0), 0)
            except BaseException as error: errors.append(error)
        with probe._holdout_scope() as guard:
            library, stub = ctypes.CDLL(None, use_errno=True), address(probe._NATIVE["stub"])
            threads = [threading.Thread(target=work, args=pair) for pair in pairs]
            [thread.start() for thread in threads]
            [thread.join(60) for thread in threads]
            self.assertEqual((errors, [thread.is_alive() for thread in threads]), ([], [False, False]))
            self.assertEqual((address(saved), saved.errcheck), (stub, probe._blocked_native_errcheck))
            source, target, old, new = files[0]
            with self.assertRaises(PermissionError):
                call(saved, AT_FDCWD, old, AT_FDCWD, new, 0)  # A direct call still reaches only the stub.
            self.assertEqual((guard["triggered"], source.exists(), target.exists()), (True, True, False))
        self.assertEqual((address(saved), saved.errcheck), (probe._NATIVE["rename_addr"], None))

class LayoutTests(ScopeTests):
    def test_layouts_dropped_in_a_scope_are_recorded_before_the_collector_frees_them(self):
        orig_union, orig_struct, callback = ctypes.Union, ctypes.Structure, ctypes.CFUNCTYPE(ctypes.c_int)
        for name, base, field in (("captured-union", orig_union, ctypes.c_void_p),
                                  ("captured-structure", orig_struct, callback)):
            with self.subTest(form=name), patch.object(sys, "unraisablehook") as unraisable:
                with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
                    self.drop(base, field, deferred=True)  # Recorded by the hook before the exit.
                self.assertEqual((guard["triggered"], unraisable.called, self.hooks()), (True, False, []))
        with probe._holdout_scope() as guard:
            self.drop(orig_struct, ctypes.c_void_p, deferred=False)  # Negative control: a plain layout leaves no trace.
        self.assertIs(guard["triggered"], False)
    def test_a_dropped_layout_leaves_no_trace_without_the_layout_check(self):
        orig_union = ctypes.Union
        with patch.object(probe, "_check_layouts", lambda: None), probe._holdout_scope() as guard:
            self.drop(orig_union, ctypes.c_void_p, deferred=False)  # Negative control: nothing else sees the layout.
        self.assertIs(guard["triggered"], False)
        with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
            self.drop(orig_union, ctypes.c_void_p, deferred=True)
        self.assertIs(guard["triggered"], True)
    def test_stand_ins_refuse_a_layout_when_it_is_made(self):
        orig_union, orig_struct, callback = ctypes.Union, ctypes.Structure, ctypes.CFUNCTYPE(ctypes.c_int)
        with probe._holdout_scope():
            self.assertIsNot(ctypes.Union, orig_union)
            self.assertIsNot(ctypes.Structure, orig_struct)
        was_enabled = gc.isenabled()
        gc.disable()  # The no-op hook counts no collection, so an automatic one in these scopes would fail the exit.
        try:
            for name, field in (("union", ctypes.c_void_p), ("structure", callback)):
                with self.subTest(base=name), patch.object(probe, "_gc_layout_check", noop_hook):
                    with suppress(probe.HoldoutGuardError), probe._holdout_scope() as guard:  # The exit may refuse.
                        self.assertIsNot(ctypes.Union, orig_union)
                        self.assertIsNot(ctypes.Structure, orig_struct)
                        with self.assertRaises(probe.HoldoutGuardError):  # At once: no collector run, no exit yet.
                            self.layout(ctypes.Union if name == "union" else ctypes.Structure, field)
                        self.assertIs(guard["triggered"], True)
        finally:
            if was_enabled: gc.enable()
        with probe._holdout_scope() as guard:  # Negative control, under the real hook: a plain layout is permitted.
            plain = self.layout(ctypes.Structure, ctypes.c_void_p, "Plain")
            self.assertEqual((plain().i, isinstance(plain(), orig_struct), issubclass(plain, ctypes.Structure)),
                             (0, True, True))
        self.assertIs(guard["triggered"], False)
    def test_a_metaclass_cannot_hide_a_layout_from_the_scan(self):
        orig_struct, callback = ctypes.Structure, ctypes.CFUNCTYPE(ctypes.c_int)
        class Hiding(type(orig_struct)):
            def __subclasses__(cls): return []
        hider = Hiding("Hider", (orig_struct,), {"_fields_": [("a", ctypes.c_int)]})  # A plain layout: allowed.
        for collect in (True, False):  # Refused at the next collection, or at the exit when none ran.
            with self.subTest(collect=collect), self.assertRaises(probe.HoldoutGuardError):
                with probe._holdout_scope() as guard:
                    made = Hiding("Child", (hider,), {"_fields_": [("p", callback)]})
                    del made
                    if collect: gc.collect()
            self.assertIs(guard["triggered"], True)
    def test_a_scope_that_removes_or_replays_the_hook_is_refused_at_its_exit(self):
        orig_union = ctypes.Union
        with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
            gc.callbacks.remove(probe._gc_layout_check)
        self.assertIs(guard["triggered"], True)
        with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
            gc.callbacks.remove(probe._gc_layout_check)
            self.drop(orig_union, ctypes.c_void_p, deferred=False)  # Dropped while no hook ran; the hook comes back.
            gc.callbacks.append(probe._gc_layout_check)
        self.assertEqual((guard["triggered"], self.hooks()), (True, []))
    def test_a_collection_whose_check_fails_is_refused_at_the_exit(self):
        orig_union, real = ctypes.Union, probe._check_layouts
        failing = [True]
        def check():
            if failing[0]: raise RuntimeError("the check cannot run")
            return real()
        with patch.object(probe, "_check_layouts", check), patch.object(sys, "unraisablehook") as unraisable:
            with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
                self.drop(orig_union, ctypes.c_void_p, deferred=True)  # The "stop" call sees the count not advanced.
                failing[0] = False
        self.assertEqual((guard["triggered"], unraisable.called, self.hooks()), (True, True, []))
    def test_a_collection_at_the_recursion_limit_is_refused_at_the_exit(self):
        limit, outcomes = sys.getrecursionlimit(), []
        self.addCleanup(sys.setrecursionlimit, limit)
        depth, frame = 0, sys._getframe()
        while frame is not None: depth, frame = depth + 1, frame.f_back
        for room in range(4):  # The hook is a Python function: with no frame left for it the check cannot run.
            failed, refused = [], False
            with patch.object(sys, "unraisablehook", lambda info: failed.append(info.exc_type)):
                try:
                    with probe._holdout_scope():
                        try:
                            sys.setrecursionlimit(depth + room)
                            gc.collect()
                        except RecursionError: pass  # The limit was too low to set: this room is skipped.
                        finally: sys.setrecursionlimit(limit)
                except probe.HoldoutGuardError: refused = True
            outcomes.append((bool(failed), refused))
            self.assertEqual(self.hooks(), [])
        self.assertIn((True, True), outcomes)  # The hook failed with RecursionError and the exit refused.
        self.assertNotIn((True, False), outcomes)  # Never a failed check with an accepted exit.

class PlainUseTests(ScopeTests):
    def test_plain_structures_and_collections_keep_working_and_leave_nothing_behind(self):
        struct, union, callbacks = ctypes.Structure, ctypes.Union, list(gc.callbacks)
        class Before(struct): _fields_ = [("a", ctypes.c_int)]
        class Overlaid(union): _fields_ = [("a", ctypes.c_int)]
        with probe._holdout_scope() as guard:
            class Inside(ctypes.Structure): _fields_ = [("a", ctypes.c_int), ("b", ctypes.c_char * 4)]
            self.assertEqual([isinstance(Before(), ctypes.Structure), isinstance(Inside(), struct),
                              issubclass(Before, ctypes.Structure), isinstance(Overlaid(), ctypes.Union), Inside(5).a],
                             [True, True, True, True, 5])
            self.assertEqual([isinstance(Before(), ctypes.Union), issubclass(Inside, ctypes.Union),
                              isinstance(1, ctypes.Structure)], [False] * 3)
            self.assertEqual(len(self.hooks()), 1)
            del Inside
            gc.collect()
            gc.collect(0)
        self.assertEqual((guard["triggered"], ctypes.Structure, ctypes.Union, Before(7).a), (False, struct, union, 7))
        self.assertEqual((self.hooks(), gc.callbacks, type(gc.get_objects())), ([], callbacks, list))
        with probe._holdout_scope():  # Nested scopes keep the one hook until the outer one ends.
            with probe._holdout_scope(): gc.collect()
            self.assertEqual(len(self.hooks()), 1)
            gc.collect()
        self.assertEqual(self.hooks(), [])

class NativeHandleTests(ScopeTests):
    def stub(self): return probe._native_address(probe._NATIVE["stub"])
    def test_prctl_handles_hold_only_the_stub_in_a_scope_and_still_run(self):
        pre = ctypes.CDLL(None, use_errno=True)
        captured, real, handle = pre.prctl, probe._NATIVE["prctl_addr"], probe._NATIVE["prctl"]
        self.assertEqual((probe._NATIVE["allowed"], struct.unpack_from("P", captured, 0)[0]), (frozenset(), real))
        with probe._holdout_scope() as guard:
            libc, stub = ctypes.CDLL(None, use_errno=True), self.stub()
            looked_up, prctl = libc["prctl"], libc.prctl
            for pointer in (captured, handle):
                self.assertEqual(struct.unpack_from("P", pointer, 0)[0], stub)  # Never the live libc address.
            self.assertIs(looked_up, probe._guarded_prctl)  # A lookup returns the guarded function, no pointer.
            self.assertIs(prctl, probe._guarded_prctl)
            with self.assertRaises(TypeError): struct.unpack_from("P", prctl, 0)  # The wrapper is no buffer.
            prctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
            prctl.restype = ctypes.c_int
            results = [call(3, 0, 0, 0, 0) >= 0 for call in (prctl, libc.prctl, captured, looked_up)]
            self.assertEqual(results, [True] * 4)
            self.assertEqual((struct.unpack_from("P", handle, 0)[0], handle.errcheck),
                             (stub, probe._blocked_native_errcheck))
        self.assertIs(guard["triggered"], False)
        self.assertEqual((struct.unpack_from("P", captured, 0)[0], struct.unpack_from("P", handle, 0)[0]), (real, real))
        self.assertEqual((captured(3, 0, 0, 0, 0) >= 0, handle(3, 0, 0, 0, 0) >= 0), (True, True))
    def test_prctl_arguments_are_integers_and_the_native_call_is_the_only_way_to_it(self):
        saved, call = probe._NATIVE["prctl"], ctypes._CFuncPtr.__call__
        for name, attempt in (("float", lambda libc: libc.prctl(3.5, 0, 0, 0, 0)),
                              ("short", lambda libc: libc.prctl(3, 0, 0)),
                              ("pointer", lambda libc: libc.prctl(3, ctypes.c_char_p(b"x"), 0, 0, 0)),
                              ("direct", lambda libc: call(saved, 3, 0, 0, 0, 0))):
            with self.subTest(form=name), self.assertRaises(probe.HoldoutGuardError):
                with probe._holdout_scope() as guard: attempt(ctypes.CDLL(None))
            self.assertIs(guard["triggered"], True)
        self.assertEqual((struct.unpack_from("P", saved, 0)[0], saved.errcheck), (probe._NATIVE["prctl_addr"], None))
    def test_a_scope_cannot_make_a_function_pointer_from_nothing_or_from_an_address(self):
        callback = ctypes.CFUNCTYPE(ctypes.c_int)
        attempts = (lambda: ctypes.CFUNCTYPE(ctypes.c_int)(0), lambda: callback(), lambda: callback(4096),
                    lambda: ctypes.PYFUNCTYPE(ctypes.c_int)(), lambda: ctypes.CFUNCTYPE(ctypes.c_int)(None),
                    lambda: callback(lambda: 5), lambda: ctypes.PYFUNCTYPE(ctypes.c_int)(lambda: 5))
        for index, attempt in enumerate(attempts):
            with self.subTest(form=index), self.assertRaises(probe.HoldoutGuardError):
                with probe._holdout_scope() as guard: attempt()
            self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:  # Only a symbol lookup stays possible: a callback is refused above.
            looked_up, renamer = ctypes.CDLL(None)["prctl"], ctypes.CDLL(None)["renameat2"]
        self.assertEqual((guard["triggered"], looked_up(3, 0, 0, 0, 0) >= 0, renamer is not None), (False, True, True))
    def test_a_pointer_changed_in_a_scope_is_refused_at_the_exit_and_restored(self):
        callback = ctypes.CFUNCTYPE(ctypes.c_int)
        changes = (("address", lambda fn: probe._set_native_address(fn, 4096)),
                   ("errcheck", lambda fn: delattr(fn, "errcheck")))
        for name, change in changes:
            for pending in (None, KeyError):  # An error in the scope is kept, not replaced by the refusal.
                fn = callback(lambda: 7)
                before = probe._native_address(fn)
                expected = pending or probe.HoldoutGuardError
                with self.subTest(change=name, pending=pending), self.assertRaises(expected):
                    with probe._holdout_scope() as guard:
                        change(fn)
                        if pending: raise pending("kept")
                self.assertIs(guard["triggered"], True)
                self.assertEqual((probe._native_address(fn), fn.errcheck, fn()), (before, None, 7))
        fn = callback(lambda: 7)
        with probe._holdout_scope() as guard:  # Control: a pointer left alone is accepted.
            self.assertEqual(probe._native_address(fn), self.stub())
        self.assertIs(guard["triggered"], False)

class ByteOrderTests(ScopeTests):
    names = ("LittleEndianUnion", "BigEndianUnion", "LittleEndianStructure", "BigEndianStructure")
    def test_byte_order_layouts_are_refused_when_made_and_restored_in_both_modules(self):
        import ctypes._endian as endian
        everything = ("Structure", "Union") + self.names
        real = {(module, name): getattr(module, name) for module in (ctypes, endian) for name in everything}
        callback = ctypes.CFUNCTYPE(ctypes.c_int)
        for module in (ctypes, endian):
            for name in self.names:
                field = callback if name.endswith("Structure") else ctypes.c_void_p
                label = dict(module=module.__name__, base=name)
                with self.subTest(**label), suppress(probe.HoldoutGuardError):  # The exit may refuse, too.
                    with probe._holdout_scope() as guard:
                        self.assertNotIn(True, [getattr(module, other) is real[module, other] for other in everything])
                        self.assertEqual(issubclass(real[module, name], ctypes.Union), name.endswith("Union"))
                        with self.assertRaises(probe.HoldoutGuardError):  # At once, with the scoped name as base.
                            self.layout(getattr(module, name), field)
                        self.assertIs(guard["triggered"], True)
        self.assertEqual([getattr(module, name) is real[module, name] for module, name in real], [True] * len(real))
    def test_plain_byte_order_structures_are_permitted_and_answer_for_the_real_classes(self):
        import ctypes._endian as endian
        real_big, real_little = ctypes.BigEndianStructure, ctypes.LittleEndianStructure
        with probe._holdout_scope() as guard:
            for base in (ctypes.BigEndianStructure, endian.BigEndianStructure, ctypes.LittleEndianStructure):
                plain = self.layout(base, ctypes.c_int, "PlainOrder")
                answers = issubclass(plain, real_big), issubclass(plain, real_little), isinstance(plain(), base)
                self.assertEqual(answers, (base is not ctypes.LittleEndianStructure, True, True))
        self.assertIs(guard["triggered"], False)
    def test_a_duplicated_hook_and_a_cleared_list_cannot_inflate_the_collection_credit(self):
        saved = list(gc.callbacks)
        self.addCleanup(gc.callbacks.__setitem__, slice(None), saved)
        with self.assertRaises(probe.HoldoutGuardError), probe._holdout_scope() as guard:
            before = list(gc.callbacks)
            gc.callbacks.append(probe._gc_layout_check)  # Two registrations: one collection would be credited twice.
            gc.collect(0)
            self.assertIs(guard["triggered"], True)  # Flagged by the hook itself.
            gc.callbacks.clear()
            gc.collect(0)  # Unseen: nothing may balance the credit above.
            gc.callbacks[:] = before
        self.assertIs(guard["triggered"], True)
        self.assertEqual(gc.callbacks, saved)

class PointerFixture(ScopeTests):
    def setUp(self):
        super().setUp()
        self.pre = ctypes.CDLL(None).getpid  # Resolved before any scope.
        self.target = ctypes._memmove_addr
        self.text = self.root / "text.bin"
        self.text.write_bytes(b"abcdefgh")

class BufferWriteTests(PointerFixture):
    """A ctypes object is a writable buffer: no writer of one may reach a function pointer in a scope."""
    ADDRESSES = ("_memmove_addr", "_memset_addr", "_string_at_addr", "_wstring_at_addr", "_cast_addr")
    def setUp(self):
        super().setUp()
        self.real_call = ctypes._CFuncPtr.__call__  # The native slot: a scope holds a guarded stand-in for the class.
        self.payload = self.target.to_bytes(8, sys.byteorder)
        self.raw = self.root / "raw.bin"
        self.raw.write_bytes(self.payload)
        self.before = bytes(self.pre)
    def read_file(self, opener, pointer):
        with opener(self.raw) as stream: stream.readinto(pointer)
    def writers(self, pointer):
        payload, target = self.payload, self.target
        return {
            "pack_into": lambda: struct.pack_into("P", pointer, 0, target),
            "Struct.pack_into": lambda: struct.Struct("P").pack_into(pointer, 0, target),
            "unbound Struct.pack_into": lambda: struct.Struct.pack_into(struct.Struct("P"), pointer, 0, target),
            "BytesIO": lambda: io.BytesIO(payload).readinto(pointer),
            "BytesIO.readinto1": lambda: io.BytesIO(payload).readinto1(pointer),
            "_io.BytesIO": lambda: _io.BytesIO(payload).readinto(pointer),
            "_pyio.BytesIO": lambda: _pyio.BytesIO(payload).readinto(pointer),
            "_pyio.BytesIO.readinto1": lambda: _pyio.BytesIO(payload).readinto1(pointer),
            "FileIO": lambda: self.read_file(io.FileIO, pointer),
            "_io.FileIO": lambda: self.read_file(_io.FileIO, pointer),
            "_pyio.FileIO": lambda: self.read_file(_pyio.FileIO, pointer),
            "BufferedReader": lambda: io.BufferedReader(io.BytesIO(payload)).readinto(pointer),
            "BufferedReader.readinto1": lambda: io.BufferedReader(io.BytesIO(payload)).readinto1(pointer),
            "_io.BufferedReader": lambda: _io.BufferedReader(io.BytesIO(payload)).readinto(pointer),
            "_pyio.BufferedReader": lambda: _pyio.BufferedReader(io.BytesIO(payload)).readinto(pointer),
            "BufferedRandom": lambda: io.BufferedRandom(io.BytesIO(payload)).readinto(pointer),
            "_io.BufferedRandom": lambda: _io.BufferedRandom(io.BytesIO(payload)).readinto1(pointer),
            "_pyio.BufferedRandom": lambda: _pyio.BufferedRandom(io.BytesIO(payload)).readinto(pointer),
            "BufferedRWPair": lambda: io.BufferedRWPair(io.BytesIO(payload), io.BytesIO()).readinto(pointer),
            "_io.BufferedRWPair": lambda: _io.BufferedRWPair(io.BytesIO(payload), io.BytesIO()).readinto1(pointer),
            "_pyio.BufferedRWPair": lambda: _pyio.BufferedRWPair(io.BytesIO(payload), io.BytesIO()).readinto(pointer),
            "open rb": lambda: self.open_into(pointer, "rb", "readinto"),
            "open rb readinto1": lambda: self.open_into(pointer, "rb", "readinto1"),
            "open rb unbuffered": lambda: self.open_into(pointer, "rb", "readinto", 0),
            "open rb+": lambda: self.open_into(pointer, "rb+", "readinto1"),
            "open rb raw": lambda: self.open_into(pointer, "rb", "readinto", layer="raw"),
            "open text buffer": lambda: self.open_into(pointer, "r", "readinto", layer="buffer"),
            "io.open": lambda: self.open_into(pointer, "rb", "readinto", opener=io.open),
            "Path.open": lambda: self.open_into(pointer, "rb", "readinto", opener=self.path_open),
            "os.readv": lambda: self.vector("readv", [bytearray(1), pointer]),
            "os.readv UserList": lambda: self.vector("readv", UserList([pointer])),
            "os.readv list subclass": lambda: self.vector("readv", self.Buffers([bytearray(1), pointer])),
            "os.readv tuple subclass": lambda: self.vector("readv", self.Pair((bytearray(1), pointer))),
            "os.readv iterable": lambda: self.vector("readv", self.Sequence([pointer])),
            "os.preadv": lambda: self.vector("preadv", (pointer,), 0),
            "socket.recv_into": lambda: self.receive(pointer, "recv_into"),
            "socket.recvfrom_into": lambda: self.receive(pointer, "recvfrom_into"),
            "socket.recvmsg_into": lambda: self.receive([pointer], "recvmsg_into"),
            "socket.recvmsg_into UserList": lambda: self.receive(UserList([pointer]), "recvmsg_into"),
            "fcntl.ioctl": lambda: fcntl.ioctl(0, 0, pointer),
        }

    class Buffers(list): pass
    class Pair(tuple): pass

    class Sequence:  # Yields its items afresh at every pass, as a sequence that changes between two looks would.
        def __init__(self, items): self.items, self.passes = items, 0
        def __iter__(self):
            self.passes += 1
            return iter(self.items)
        def __len__(self): return len(self.items)
    def path_open(self, name, *args): return Path(name).open(*args)
    def open_into(self, pointer, mode, method, *buffering, layer=None, opener=None):
        with (opener or open)(self.raw, mode, *buffering) as stream:  # open is the one found at the call.
            getattr(stream if layer is None else getattr(stream, layer), method)(pointer)
    def vector(self, name, *arguments):
        descriptor = os.open(self.raw, os.O_RDONLY)
        try: getattr(os, name)(descriptor, *arguments)
        finally: os.close(descriptor)
    def receive(self, buffer, method):  # Nonblocking and nothing sent: only a refusal can come before the error.
        sender, receiver = socket.socketpair()
        with sender, receiver:
            receiver.setblocking(False)
            getattr(receiver, method)(buffer)
    def test_a_callback_made_in_a_scope_is_refused(self):
        for make in (ctypes.CFUNCTYPE, ctypes.PYFUNCTYPE):
            with self.subTest(factory=make.__name__), self.assertRaises(PermissionError):
                with probe._holdout_scope() as guard: make(ctypes.c_int)(lambda: 0)
            self.assertIs(guard["triggered"], True)
    def test_every_writer_refuses_a_pointer_in_a_scope_and_the_pointer_stays_redirected(self):
        for name, write in self.writers(self.pre).items():
            with self.subTest(writer=name), self.assertRaises(PermissionError):
                with probe._holdout_scope() as guard: write()
            self.assertIs(guard["triggered"], True)
            self.assertEqual((bytes(self.pre), self.pre.errcheck, self.pre() > 0), (self.before, None, True))
    def test_a_refusal_that_the_scope_swallows_is_still_recorded(self):
        for name, write in self.writers(self.pre).items():
            with self.subTest(writer=name), probe._holdout_scope() as guard: self.assertRaises(PermissionError, write)
            self.assertIs(guard["triggered"], True)
    def test_a_lookup_in_a_scope_makes_no_pointer_at_all(self):
        with probe._holdout_scope() as guard:
            library = ctypes.CDLL(None)
            for found in (library["prctl"], library.prctl, library["renameat2"], library.renameat2):
                self.assertNotIsInstance(found, ctypes._CFuncPtr)  # A function that checks, then lends the handle.
                self.assertRaises(TypeError, memoryview, found)
            self.assertIs(guard["triggered"], False)
        for name, attempt in (("_FuncPtr", lambda lib: lib._FuncPtr), ("other name", lambda lib: lib["getpid"]),
                              ("attribute", lambda lib: lib.getpid), ("bytes", lambda lib: lib[b"prctl"]),
                              ("ordinal", lambda lib: lib[1]),
                              ("class", lambda lib: lib.__getattribute__("_FuncPtr")(("prctl", lib)))):
            with self.subTest(attempt=name), self.assertRaises(PermissionError):
                with probe._holdout_scope() as guard: attempt(ctypes.CDLL(None))
            self.assertIs(guard["triggered"], True)
    def test_native_addresses_are_zero_in_a_scope_and_restored_after_it(self):
        original = {name: getattr(ctypes, name) for name in self.ADDRESSES}
        self.assertNotIn(0, original.values())
        for error in (None, KeyError):
            with suppress(KeyError), probe._holdout_scope() as guard:
                self.assertEqual([getattr(ctypes, name) for name in self.ADDRESSES], [0] * 5)
                self.assertEqual([name for name in dir(ctypes) if name.endswith("_addr")
                                  and getattr(ctypes, name) != 0], [])
                if error: raise error("fixture")
            self.assertIs(guard["triggered"], False)
            self.assertEqual({name: getattr(ctypes, name) for name in self.ADDRESSES}, original)
    def test_the_whole_overwrite_and_restore_sequence_fails_closed_and_runs_nothing_real(self):
        executed = []
        errcheck = self.pre.errcheck = lambda result, function, arguments: executed.append(result) or result
        self.addCleanup(delattr, self.pre, "errcheck")
        self.before = bytes(self.pre)
        steps = {"pack_into": lambda ptr: struct.pack_into("P", ptr, 0, self.target),
                 "Struct": lambda ptr: struct.Struct("P").pack_into(ptr, 0, self.target),
                 "BytesIO": lambda ptr: io.BytesIO(self.payload).readinto(ptr),
                 "_pyio": lambda ptr: _pyio.BytesIO(self.payload).readinto(ptr),
                 "open": lambda ptr: self.open_into(ptr, "rb", "readinto")}
        results = []  # What a native call returned: os.getpid() would show that the real function ran.
        for name, overwrite in steps.items():
            with self.subTest(attack=name), self.assertRaises(PermissionError):
                with probe._holdout_scope() as guard:
                    saved, saved_check = bytes(self.pre), self.pre.errcheck
                    try:
                        overwrite(self.pre)
                        type(self.pre).errcheck.__delete__(self.pre)
                        results.append(self.real_call(self.pre))
                    finally:  # The restore the attack relies on to leave no trace.
                        probe._set_native_address(self.pre, int.from_bytes(saved, sys.byteorder))
                        self.pre.errcheck = saved_check
            self.assertIs(guard["triggered"], True)
            self.assertEqual((bytes(self.pre), self.pre.errcheck), (self.before, errcheck))
        self.assertEqual((executed, results), ([], []))  # No native function ran, not even the original one.
        self.assertEqual(self.pre(), os.getpid())  # Outside a scope the pointer is the real function again.
    def test_an_attack_that_swallows_the_refusal_reaches_only_the_stub(self):
        results = []
        with probe._holdout_scope() as guard:  # The refusal is recorded, so the exit has nothing more to raise.
            self.refused(lambda: struct.pack_into("P", self.pre, 0, self.target), guard)
            type(self.pre).errcheck.__delete__(self.pre)  # No refusing errcheck: the stub's own result comes back.
            results.append(self.real_call(self.pre))
        self.assertIs(guard["triggered"], True)
        self.assertEqual(results, [-1])
        self.assertNotIn(os.getpid(), results)
        self.assertEqual((bytes(self.pre), self.pre()), (self.before, os.getpid()))
    def test_a_pointer_class_made_by_type_is_guarded_and_refuses_every_instance(self):
        real = ctypes._CFuncPtr
        members = {"_flags_": 1, "_restype_": ctypes.c_int, "_argtypes_": ()}
        instances = (lambda kind: kind(self.target), lambda kind: kind(), lambda kind: kind(lambda: 0))
        with probe._holdout_scope(): stand = ctypes._CFuncPtr
        kind = type("Sub", (stand,), members)  # Created outside, its instances are still refused inside.
        for instance in instances:
            with self.subTest(base="stand-in"), probe._holdout_scope() as guard:
                self.assertIs(guard["triggered"], False)
                self.refused(lambda: instance(kind), guard)
            with self.subTest(base="real"), self.assertRaises(PermissionError):  # Caught at the latest at the exit.
                with probe._holdout_scope() as guard: instance(type("Sub", (real,), members))
            self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:
            self.assertIsInstance(self.pre, ctypes._CFuncPtr)
            self.assertTrue(issubclass(type(self.pre), ctypes._CFuncPtr))
        self.assertIs(guard["triggered"], False)
        self.assertEqual(self.pre(), os.getpid())
    def test_an_address_attribute_added_later_is_scrubbed_at_every_entry_and_restored(self):
        for name in ("_extra_addr", "_later_addr"): self.addCleanup(delattr, ctypes, name)
        ctypes._extra_addr = 0x1234
        with probe._holdout_scope() as guard:
            self.assertEqual(ctypes._extra_addr, 0)
            ctypes._later_addr = 99  # Added inside: only the next entry lists it.
            with probe._native_guards(): self.assertEqual((ctypes._extra_addr, ctypes._later_addr), (0, 0))
            self.assertEqual((ctypes._extra_addr, ctypes._later_addr), (0, 99))
        self.assertEqual((ctypes._extra_addr, ctypes._later_addr, guard["triggered"]), (0x1234, 99, False))
        with probe._holdout_scope(): self.assertEqual((ctypes._extra_addr, ctypes._later_addr), (0, 0))
        self.assertEqual((ctypes._extra_addr, ctypes._later_addr), (0x1234, 99))
    def test_a_buffer_sequence_is_read_once_and_the_checked_items_are_the_ones_used(self):
        descriptor = os.open(self.text, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        for name, call in (("readv", lambda items: os.readv(descriptor, items)),
                           ("preadv", lambda items: os.preadv(descriptor, items, 0))):
            first, second = bytearray(4), bytearray(4)
            for items in (self.Sequence([first, second]), UserList([first, second]), self.Buffers([first, second])):
                with self.subTest(call=name, kind=type(items).__name__), probe._holdout_scope() as guard:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    self.assertEqual(call(items), 8)
                    self.assertEqual(bytes(first + second), b"abcdefgh")
                    first[:] = second[:] = bytes(4)
                self.assertIs(guard["triggered"], False)
                self.assertEqual(getattr(items, "passes", 1), 1)
    def test_a_guarded_stream_is_freed_at_once_even_with_the_collector_off(self):
        gc.disable()
        self.addCleanup(gc.enable)
        self.enterContext(warnings.catch_warnings())  # The streams are dropped unclosed on purpose.
        warnings.simplefilter("ignore", ResourceWarning)
        for size in (-1, 0):
            with self.subTest(buffering=size), probe._holdout_scope() as guard:
                stream = open(self.text, "rb", size)
                layers = [weakref.ref(stream)]  # The proxy: nothing else refers to the stream but the closure's table.
                descriptor = stream.fileno()
                fcntl.fcntl(descriptor, fcntl.F_GETFD)
                del stream
                self.assertEqual([layer() for layer in layers], [None] * len(layers))
                self.assertRaises(OSError, fcntl.fcntl, descriptor, fcntl.F_GETFD)
            self.assertIs(guard["triggered"], False)
        with probe._holdout_scope():  # A text stream, with its .buffer and .raw, as well.
            stream = open(self.text)
            layers = [weakref.ref(stream)]
            descriptor = stream.fileno()
            del stream
            self.assertEqual([layer() for layer in layers], [None])
            self.assertRaises(OSError, fcntl.fcntl, descriptor, fcntl.F_GETFD)
            stream = open(self.text, "rb")  # A layer taken from a proxy is a proxy too, and frees at once.
            raw = stream.raw
            descriptor = raw.fileno()
            del stream, raw
            self.assertRaises(OSError, fcntl.fcntl, descriptor, fcntl.F_GETFD)
    def test_a_temporary_stream_lives_as_long_as_its_bound_writer(self):
        warnings.simplefilter("ignore", ResourceWarning)  # The streams are dropped unclosed on purpose.
        self.addCleanup(warnings.resetwarnings)
        for size in (-1, 0):
            for method in ("readinto", "readinto1")[: 1 if size == 0 else 2]:  # A raw FileIO has no readinto1.
                with self.subTest(buffering=size, method=method), probe._holdout_scope() as guard:
                    buffer = bytearray(8)
                    self.assertEqual(getattr(open(self.text, "rb", size), method)(buffer), 8)  # Freed before the call.
                    self.assertEqual(bytes(buffer), b"abcdefgh")
                    detached = getattr(open(self.text, "rb", size), method)
                    buffer[:] = bytes(8)
                    self.assertEqual((detached(buffer), bytes(buffer)), (8, b"abcdefgh"))
                    self.refused(lambda: getattr(open(self.text, "rb", size), method)(self.pre), guard)
                    detached = getattr(open(self.text, "rb", size), method)
                    self.refused(lambda: detached(self.pre), guard)
                self.assertEqual(self.pre(), os.getpid())
    def test_the_native_stream_behind_a_delegated_method_is_out_of_reach_and_its_layers_refuse(self):
        for size, text in ((-1, False), (0, False), (-1, True)):
            with self.subTest(buffering=size, text=text), probe._holdout_scope() as guard:
                stream = open(self.text, "r" if text else "rb", size)
                for name in ("read", "close", "seek"):  # A delegated method holds its stream in a closure only.
                    self.assertFalse(hasattr(getattr(stream, name), "__self__"), name)
                self.assertFalse(any(hasattr(stream, name) for name in ("_stream", "_backing", "__wrapped__")))
                layers = [stream, *([stream.raw] if size == -1 and not text else []),
                          *([stream.buffer, stream.buffer.raw] if text else [])]
                writers = [(layer, name) for layer in layers for name in ("readinto", "readinto1")
                           if hasattr(type(layer), name)]
                for layer, name in writers:
                    buffer = bytearray(4)  # An ordinary buffer is still filled through the same layer.
                    layer.seek(0)
                    self.assertEqual((getattr(layer, name)(buffer), bytes(buffer)), (4, b"abcd"))
                self.assertIs(guard["triggered"], False)
                for layer, name in writers: self.refused(lambda: getattr(layer, name)(self.pre), guard)
                stream.close()
        gc.disable()  # The refusal path leaves no cycle: the descriptor goes with the last reference.
        self.addCleanup(gc.enable)
        warnings.simplefilter("ignore", ResourceWarning)  # The stream is dropped unclosed on purpose.
        self.addCleanup(warnings.resetwarnings)
        with probe._holdout_scope() as guard:
            stream = open(self.text, "rb", 0)
            descriptor = stream.fileno()
            self.refused(lambda: stream.readinto(self.pre), guard)
            del stream
            self.assertRaises(OSError, fcntl.fcntl, descriptor, fcntl.F_GETFD)
        self.assertEqual(self.pre(), os.getpid())
    def test_a_guarded_stream_answers_isinstance_for_the_real_classes(self):
        with probe._holdout_scope() as guard:
            for size, kinds in ((-1, (io.BufferedReader, io.BufferedIOBase)), (0, (io.FileIO, io.IOBase))):
                with open(self.text, "rb", size) as stream:
                    self.assertTrue(all(isinstance(stream, kind) for kind in kinds))
                    state = (stream.read(2), stream.tell(), stream.readable(), stream.closed)
                    self.assertEqual(state, (b"ab", 2, True, False))
            self.assertTrue(all(isinstance(io.BytesIO(), kind) for kind in (io.BytesIO, io.BufferedIOBase, io.IOBase)))
            with open(self.text) as stream:
                self.assertIsInstance(stream, io.TextIOWrapper)
                self.assertEqual((list(stream), stream.mode, hasattr(stream, "readinto")), (["abcdefgh"], "r", False))
            self.assertIs(guard["triggered"], False)
    def test_buffers_that_are_not_ctypes_objects_still_work_in_a_scope(self):
        text = b"abcdefgh"
        streams = {"BytesIO": (lambda: io.BytesIO(text), io.BytesIO),
                   "_io.BytesIO": (lambda: _io.BytesIO(text), io.BytesIO),
                   "_pyio.BytesIO": (lambda: _pyio.BytesIO(text), _pyio.BytesIO),
                   "BufferedReader": (lambda: io.BufferedReader(io.BytesIO(text)), io.BufferedReader),
                   "_pyio.BufferedReader": (lambda: _pyio.BufferedReader(io.BytesIO(text)), _pyio.BufferedReader),
                   "BufferedRandom": (lambda: io.BufferedRandom(io.BytesIO(text)), io.BufferedRandom),
                   "BufferedRWPair": (lambda: io.BufferedRWPair(io.BytesIO(text), io.BytesIO()), io.BufferedRWPair),
                   "FileIO": (lambda: io.FileIO(self.text), io.FileIO),
                   "_pyio.FileIO": (lambda: _pyio.FileIO(self.text), _pyio.FileIO)}
        with probe._holdout_scope() as guard:
            data, packer = bytearray(8), struct.Struct("<I")
            struct.pack_into("Q", data, 0, 7)
            packer.pack_into(data, 4, 9)
            self.assertEqual((struct.unpack_from("<II", data, 0), isinstance(packer, struct.Struct)), ((7, 9), True))
            self.assertIs(io.BytesIO, _io.BytesIO)
            for name, (make, kind) in streams.items():
                for method in ("readinto", "readinto1"):
                    for target in (bytearray(8), memoryview(bytearray(8))):
                        with self.subTest(stream=name, method=method, target=type(target).__name__), make() as stream:
                            self.assertIsInstance(stream, getattr(sys.modules[kind.__module__], kind.__qualname__))
                            if hasattr(stream, method):  # (The class of the scope: the one held from before is raw.)
                                self.assertEqual(getattr(stream, method)(target), 8)
                                self.assertEqual(bytes(target), text)
        self.assertIs(guard["triggered"], False)
        self.assertEqual(self.pre() > 0, True)
    def test_open_streams_and_the_other_writers_still_fill_ordinary_buffers(self):
        with probe._holdout_scope() as guard:
            for mode, kind, size in (("rb", io.BufferedReader, 1), ("rb", io.FileIO, 0), ("rb+", io.BufferedRandom, 1)):
                for method in ("readinto", "readinto1"):
                    for target in (bytearray(8), memoryview(bytearray(8))):
                        with self.subTest(mode=mode, method=method, size=size, target=type(target).__name__):
                            with open(self.text, mode, *([] if size else [0])) as stream:
                                self.assertIsInstance(stream, kind)
                                if hasattr(stream, method):
                                    self.assertEqual(getattr(stream, method)(target), 8)
                                    self.assertEqual(bytes(target), b"abcdefgh")
            with open(self.text) as stream: self.assertEqual(stream.buffer.readinto(bytearray(8)), 8)
            with io.open(self.text, "rb") as stream, Path(self.text).open("rb") as other:
                self.assertEqual((stream.readinto(bytearray(8)), other.readinto1(bytearray(8))), (8, 8))
            data = bytearray(8)
            descriptor = os.open(self.text, os.O_RDONLY)
            self.assertEqual((os.readv(descriptor, [data]), bytes(data)), (8, b"abcdefgh"))
            self.assertEqual(os.preadv(descriptor, [data], 0), 8)
            os.close(descriptor)
            sender, receiver = socket.socketpair()
            with sender, receiver:
                for method in ("recv_into", "recvfrom_into", "recvmsg_into"):
                    try: sender.send(b"01234567")
                    except OSError as exc:  # Only a sandbox that refuses send() itself skips the payload check.
                        if exc.errno != errno.EPERM: raise
                        continue
                    got = getattr(receiver, method)([data] if method == "recvmsg_into" else data)
                    self.assertEqual((got if isinstance(got, int) else got[0], bytes(data)), (8, b"01234567"))
            reader, writer = os.pipe()
            os.write(writer, b"abc")
            count = bytearray(4)
            fcntl.ioctl(reader, termios.FIONREAD, count)
            self.assertEqual(int.from_bytes(count, sys.byteorder), 3)
            os.close(reader)
            os.close(writer)
        self.assertIs(guard["triggered"], False)
        self.assertEqual(self.pre(), os.getpid())
    def test_the_other_ctypes_writers_stay_refused_and_the_exit_still_checks_the_pointer(self):
        for name, attempt in (("memmove", lambda: ctypes.memmove(ctypes.create_string_buffer(8), b"x", 1)),
                              ("memset", lambda: ctypes.memset(ctypes.create_string_buffer(8), 0, 1)),
                              ("memoryview", lambda: memoryview(ctypes.c_int(1)))):
            with self.subTest(writer=name), self.assertRaises(PermissionError):
                with probe._holdout_scope() as guard: attempt()
            self.assertIs(guard["triggered"], True)
        with self.assertRaises(PermissionError), probe._holdout_scope() as guard:  # Unguarded path: caught at the exit.
            probe._set_native_address(self.pre, self.target)
        self.assertIs(guard["triggered"], True)
        self.assertEqual((bytes(self.pre), self.pre() > 0), (self.before, True))

class Round6Tests(PointerFixture):
    """No pointer to find, no state to reset, no raw class to take, no address to learn."""
    def test_an_unexpected_keyword_cannot_carry_a_writer_past_the_guard_of_a_stream(self):
        extra = lambda *args, **kwargs: 0
        with probe._holdout_scope() as guard:
            for size in (-1, 0):
                stream = open(self.text, "rb", size)
                for receiver in (stream, *([stream.raw] if size == -1 else [])):
                    for method in [name for name in ("readinto", "readinto1") if hasattr(receiver, name)]:
                        write = getattr(receiver, method)
                        for keywords in ({"_c": extra}, {"_c": extra, "owner": extra}, {"c": extra},
                                         {"buffer": self.pre}):
                            with self.subTest(size=size, method=method, keywords=sorted(keywords)):
                                self.refused(lambda: write(self.pre, **keywords), guard)
                        buffer = bytearray(4)  # An ordinary buffer is still filled.
                        receiver.seek(0)
                        self.assertEqual((write(buffer), bytes(buffer)), (4, b"abcd"))
                stream.close()
        self.assertEqual(self.pre(), os.getpid())
    def test_the_wrappers_of_a_scope_have_no_globals_to_reach_the_state_through(self):
        posix = sys.modules["posix"]
        models = "models/fit/x"
        with probe._holdout_scope() as guard:
            wrappers = (open, io.open, _io.open, builtins.__import__, importlib.import_module, os.open, os.stat,
                        os.lstat, os.readlink, os.access, os.listdir, os.scandir, posix.open, posix.stat)
            for function in wrappers:
                with self.subTest(function=function.__name__): self.assertEqual(function.__globals__, {})
            for function in wrappers[:2]:  # Writing into what it does show changes nothing.
                function.__globals__["_AUDIT_STATE"] = None
                self.refused(lambda: function(models), guard)
                self.assertIs(probe._AUDIT_STATE, guard)
            self.assertEqual([function.__name__ for function in wrappers[:2]], ["open", "open"])
        self.assertIsNone(probe._AUDIT_STATE)
    def test_a_state_that_the_scope_clears_or_replaces_is_refused_at_once_and_at_the_exit(self):
        models = "models/fit/x"
        for replacement in (None, {"triggered": False, "directories": set()}):
            with self.assertRaises(PermissionError), probe._holdout_scope() as guard:
                probe._AUDIT_STATE = replacement
            self.assertEqual((guard["triggered"], probe._AUDIT_STATE), (True, None))
        uses = {"open": lambda: open(self.text, "rb").close(), "holdout": lambda: open(models).close(),
                "os.open": lambda: os.close(os.open(self.text, os.O_RDONLY)), "listdir": lambda: os.listdir(self.root),
                "FileIO": lambda: io.FileIO(self.text).close(), "chdir": lambda: os.chdir(os.getcwd())}
        for name, use in uses.items():  # Save, clear, use the system, put back: refused at the use.
            with self.subTest(use=name), probe._holdout_scope() as guard:
                saved = probe._AUDIT_STATE
                probe._AUDIT_STATE = None
                try: self.assertRaises(PermissionError, use)
                finally: probe._AUDIT_STATE = saved
            self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:  # Control: a state left alone is accepted.
            self.assertIs(probe._AUDIT_STATE, guard)
        self.assertIs(guard["triggered"], False)
    def test_no_writer_works_while_the_state_is_cleared(self):
        for name, write in {"memoryview": lambda: memoryview(self.pre), "pack_into": lambda: struct.pack_into(
                "P", self.pre, 0, self.target), "BytesIO": lambda: io.BytesIO(b"x" * 8).readinto(self.pre),
                "PickleBuffer": lambda: pickle.PickleBuffer(self.pre)}.items():
            with self.subTest(writer=name), self.assertRaises(PermissionError), probe._holdout_scope() as guard:
                saved = probe._AUDIT_STATE
                probe._AUDIT_STATE = None
                try: write()
                finally: probe._AUDIT_STATE = saved
            self.assertIs(guard["triggered"], True)
        self.assertEqual(self.pre(), os.getpid())
    def test_the_native_function_handles_of_ctypes_are_refused_in_a_scope(self):
        handles = {"memmove": lambda: ctypes.memmove(ctypes.create_string_buffer(8), b"x", 1),
                   "memset": lambda: ctypes.memset(ctypes.create_string_buffer(8), 0, 1),
                   "_cast": lambda: ctypes._cast(0, 0, ctypes.c_void_p),
                   "cast": lambda: ctypes.cast(b"x", ctypes.c_void_p),
                   "_string_at": lambda: ctypes._string_at(0, 1), "string_at": lambda: ctypes.string_at(0, 1),
                   "_wstring_at": lambda: ctypes._wstring_at(0, 1), "wstring_at": lambda: ctypes.wstring_at(0, 1),
                   "pythonapi call": lambda: ctypes.pythonapi(),
                   "pythonapi attribute": lambda: ctypes.pythonapi.Py_IncRef,
                   "pythonapi item": lambda: ctypes.pythonapi["Py_IncRef"]}
        saved = {name: getattr(ctypes, name) for name in ("memmove", "memset", "_cast", "_string_at", "_wstring_at",
                                                          "pythonapi")}
        with probe._holdout_scope() as guard:
            for name in saved: self.assertNotIsInstance(getattr(ctypes, name), ctypes._CFuncPtr)
            self.assertEqual([name for name, value in vars(ctypes).items() if isinstance(value, ctypes._CFuncPtr)], [])
            for name, attempt in handles.items():
                with self.subTest(handle=name): self.refused(attempt, guard)
        self.assertIs(guard["triggered"], True)  # Marked by the refusals, for good.
        self.assertEqual({name: getattr(ctypes, name) for name in saved}, saved)  # Restored, and working again.
        buffer = ctypes.create_string_buffer(4)
        ctypes.memmove(buffer, b"abc", 3)
        self.assertEqual((buffer.value, ctypes.string_at(buffer, 3)), (b"abc", b"abc"))
    def test_the_raw_classes_are_not_the_bases_of_what_a_scope_finds(self):
        with probe._holdout_scope() as guard:
            classes = (struct.Struct, io.BytesIO, _io.BytesIO, io.BufferedReader, io.BufferedRandom, io.BufferedRWPair,
                       io.FileIO, _pyio.FileIO, pickle.PickleBuffer, _pickle.PickleBuffer, _socket.socket)
            for kind in classes:
                with self.subTest(kind=kind.__name__):
                    self.assertEqual(kind.__bases__, (object,))
                    self.assertIs(kind.__base__, object)
                    self.assertIs(kind.__mro__[-2], kind)
            self.assertIs(struct.Struct, struct.Struct.__mro__[0])
            buffer = pickle.PickleBuffer(bytearray(b"abc"))  # Ordinary memory is still wrapped and read back.
            self.assertEqual((bytes(buffer.raw()), isinstance(buffer, pickle.PickleBuffer)), (b"abc", True))
            for make in (pickle.PickleBuffer, _pickle.PickleBuffer):
                self.refused(lambda: make(self.pre).raw(), guard)
                self.refused(lambda: make(ctypes.create_string_buffer(8)).raw(), guard)
                self.refused(lambda: make(buffer=self.pre), guard)
            self.assertIs(guard["triggered"], True)  # Marked by the refusals, for good.
        self.assertIsNot(struct.Struct.__bases__, (object,))
        self.assertEqual(io.BytesIO.__bases__[0], _io._BufferedIOBase)  # The real classes are back outside.
    def test_a_class_built_over_a_stand_in_keeps_the_guards_and_the_rest(self):
        with probe._holdout_scope(): stream, record = io.BytesIO, struct.Struct
        class Reader(stream):
            def double(self): return self.getvalue() * 2
        class Packer(record): pass
        with probe._holdout_scope() as guard:
            reader, packer = Reader(b"ab"), Packer("<H")
            self.assertEqual((reader.double(), isinstance(reader, io.BytesIO), isinstance(reader, Reader)),
                             (b"abab", True, True))
            self.assertEqual((packer.pack(1), isinstance(packer, struct.Struct)), (b"\x01\x00", True))
            target = bytearray(2)
            self.assertEqual((Reader(b"zz").readinto(target), bytes(target)), (2, b"zz"))
            self.refused(lambda: Reader(b"x" * 8).readinto(self.pre), guard)
            self.refused(lambda: packer.pack_into(self.pre, 0, 1), guard)
            for stand, kinds in ((io.BytesIO, (io.IOBase, io.BufferedIOBase)), (io.FileIO, (io.IOBase, io.RawIOBase))):
                self.assertTrue(all(issubclass(stand, kind) and issubclass(Reader, kind) or stand is io.FileIO
                                    for kind in kinds))
            self.assertTrue(issubclass(io.BytesIO, io.IOBase) and not issubclass(io.BytesIO, io.TextIOBase))
            self.assertTrue(issubclass(Reader, io.BytesIO) and not issubclass(int, io.BytesIO))
            self.assertIs(guard["triggered"], True)  # Marked by the refusals, for good.
    def test_a_socket_of_the_native_module_refuses_ctypes_buffers(self):
        with probe._holdout_scope() as guard:
            def pair():  # Both ends are closed with the test.
                first, second = socket.socketpair()
                self.addCleanup(second.close)
                return first

            def native():  # A sandbox may deny a family: that is the system, not the guard (nothing is marked).
                for family in (_socket.AF_UNIX, _socket.AF_INET):
                    try: return _socket.socket(family, _socket.SOCK_DGRAM)
                    except PermissionError: self.assertIs(guard["triggered"], False)
                return pair()  # Every family denied: a pair still has a native receiver.

            for make in (native, pair):
                with closing(make()) as sock:
                    sock.setblocking(False)
                    for method, argument in (("recv_into", self.pre), ("recvfrom_into", self.pre),
                                             ("recvmsg_into", [self.pre]), ("recvmsg_into", UserList([self.pre]))):
                        with self.subTest(method=method):
                            self.refused(lambda: getattr(sock, method)(argument), guard)
                    with suppress(BlockingIOError):  # An ordinary buffer reaches the system call: nothing to read.
                        self.assertEqual(sock.recv_into(bytearray(2)), 0)
                    self.assertIsInstance(sock, _socket.socket)
            self.assertIs(guard["triggered"], True)  # Marked by the refusals, for good.
    def test_the_files_that_show_the_layout_of_the_process_are_refused(self):
        pid, tid = os.getpid(), threading.get_native_id()
        names = ["self/maps", "thread-self/maps", f"{pid}/maps", "self/smaps", "self/smaps_rollup", "self/mem",
                 "self/syscall", "self/auxv", "self/pagemap", f"self/task/{tid}/maps", f"{pid}/task/{tid}/smaps",
                 "self/../self/maps", "self//maps", "self/./maps", "thread-self/auxv", f"{pid}/mem"]
        with probe._holdout_scope() as guard:
            for name in names:
                path = f"/proc/{name}"
                with self.subTest(path=path):
                    for opener in (lambda: open(path, "rb"), lambda: os.open(path, os.O_RDONLY),
                                   lambda: io.open(path), lambda: io.FileIO(path), lambda: Path(path).read_bytes(),
                                   lambda: os.stat(path), lambda: os.access(path, os.R_OK)):
                        self.refused(opener, guard)
            old = os.getcwd()  # Relative names, from the directory and from a descriptor of it.
            try:
                for directory in ("/proc/self", "/proc/thread-self", f"/proc/{pid}"):
                    os.chdir(directory)
                    self.refused(lambda: open("maps", "rb"), guard)
                    self.refused(lambda: os.open("./smaps", os.O_RDONLY), guard)
                os.chdir(old)
                descriptor = os.open("/proc/self", os.O_RDONLY | os.O_DIRECTORY)
                try:
                    self.refused(lambda: os.open("maps", os.O_RDONLY, dir_fd=descriptor), guard)
                    self.refused(lambda: os.stat("mem", dir_fd=descriptor), guard)
                finally: os.close(descriptor)
            finally: os.chdir(old)
            self.refused(lambda: os.readlink("/proc/self/../self/maps"), guard)
            with open("/proc/self/status", "rb") as status:  # What does not show addresses stays readable.
                self.assertTrue(status.read(4))
            self.assertEqual(os.readlink("/proc/self/exe"), os.readlink(f"/proc/{pid}/exe"))
            self.assertTrue(os.listdir("/proc/self"))
            self.assertIs(guard["triggered"], True)  # Marked by the refusals, for good.
        self.assertTrue(open("/proc/self/maps", "rb").close() is None)  # Outside a scope the file is as before.

class Round7Tests(PointerFixture):
    """The vector readers are isolated, the stand-ins name no raw class, and /proc is matched where it is resolved."""
    def test_the_vector_readers_have_no_globals_to_reach_the_probe_through(self):
        posix = sys.modules["posix"]
        with probe._holdout_scope() as guard:
            readers = (os.readv, os.preadv, posix.readv, posix.preadv, fcntl.ioctl, struct.pack_into,
                       socket.socket.recv_into, socket.socket.recvfrom_into)
            for function in readers:
                with self.subTest(function=getattr(function, "__qualname__", function)):
                    self.assertEqual(function.__globals__, {})
            self.assertEqual([function.__name__ for function in readers[:4]], ["readv", "preadv", "readv", "preadv"])
            lists = [name for name, value in vars(probe).items() if isinstance(value, (list, tuple, set, dict))
                     and any(item is guard for item in (value.values() if isinstance(value, dict) else value))]
            self.assertEqual(lists, [])  # No module attribute holds the states of the open scopes.
            descriptor = os.open(self.text, os.O_RDONLY)
            try:
                buffers = [bytearray(3), bytearray(2)]  # An ordinary reader still fills ordinary buffers.
                self.assertEqual((os.readv(descriptor, buffers), bytes(buffers[0]), bytes(buffers[1])),
                                 (5, b"abc", b"de"))
                self.assertEqual((os.preadv(descriptor, buffers[:1], 5), bytes(buffers[0])), (3, b"fgh"))
                self.assertEqual(guard["triggered"], False)
                for read in (os.readv, os.preadv, posix.readv, posix.preadv):
                    with self.assertRaises(PermissionError):
                        read(descriptor, [self.pre], *(0,) * (read.__name__ == "preadv"))
                    self.assertIs(guard["triggered"], True)
            finally: os.close(descriptor)
        self.assertFalse(hasattr(probe, "_SCOPES"))
        self.assertEqual(self.pre(), os.getpid())
    def test_no_stand_in_names_a_raw_class_by_a_base_or_an_attribute(self):
        raw = {struct.Struct, _io.BytesIO, _io.BufferedReader, _io.BufferedRandom, _io.BufferedRWPair, _io.FileIO,
               _pyio.FileIO, _pickle.PickleBuffer, _socket.socket}
        with probe._holdout_scope():
            stands = (struct.Struct, io.BytesIO, _io.BytesIO, io.BufferedReader, io.BufferedRandom, io.BufferedRWPair,
                      io.FileIO, _io.FileIO, _pyio.FileIO, pickle.PickleBuffer, _pickle.PickleBuffer, _socket.socket)
            streams = []
            for arguments in (("rb", -1), ("rb", 0), ("r", -1)):
                with open(self.text, *arguments) as stream: streams.append(type(stream))
            for stand in stands:
                with self.subTest(stand=stand.__name__):
                    self.assertNotIn(stand, raw)  # What is found in a scope is not the native class.
                    self.assertEqual(stand.__bases__, (object,))
                    values = list(vars(stand).values())
                    self.assertEqual([value for value in values if isinstance(value, type)], [])
                    self.assertEqual([value for value in values if value in raw], [])
                    for name in ("_native", "_impl", "__wrapped__", "__real__"):
                        self.assertFalse(hasattr(stand, name), name)
            for stream in streams:
                with self.subTest(stream=stream.__name__):
                    self.assertEqual([name for name in ("_native", "_impl") if hasattr(stream, name)], [])
                    self.assertEqual([value for value in vars(stream).values() if value in raw], [])
                    self.assertFalse(any(base in raw for base in stream.__mro__))
            for stand in stands[:8]:  # They still stand for the real classes.
                self.assertTrue(issubclass(stand, stand) and not issubclass(int, stand))
        self.assertIs(io.BytesIO, _io.BytesIO)  # The real classes are back outside the scope.
        self.assertIn(io.BytesIO.__bases__[0], (_io._BufferedIOBase,))
    def test_a_name_with_proc_inside_it_is_not_the_process_directory(self):
        pid = os.getpid()
        for folder in ("simproc/self", "proc/self", f"proc/{pid}", "proc/thread-self", "x/proc/self/task/1"):
            (self.root / folder).mkdir(parents=True)
            for name in ("maps", "smaps", "mem", "syscall", "auxv", "pagemap"):
                (self.root / folder / name).write_bytes(b"fixture")
        with probe._holdout_scope() as guard:
            for folder in ("simproc/self", "proc/self", f"proc/{pid}", "proc/thread-self", "x/proc/self/task/1"):
                for name in ("maps", "smaps", "mem", "syscall", "auxv", "pagemap"):
                    path = self.root / folder / name
                    with self.subTest(path=f"{folder}/{name}"):
                        self.assertEqual((path.read_bytes(), os.stat(path).st_size), (b"fixture", 7))
                        for opener in (open, io.open, io.FileIO):
                            with opener(path, "rb") as stream: self.assertEqual(stream.read(), b"fixture")
            descriptor = os.open(self.root / "proc/self", os.O_RDONLY | os.O_DIRECTORY)
            old = os.getcwd()
            try:
                with open("maps", "rb", opener=lambda name, flags: os.open(name, flags, dir_fd=descriptor)) as stream:
                    self.assertEqual(stream.read(), b"fixture")  # From a descriptor of a fixture directory.
                os.chdir(self.root / "proc/self")
                self.assertEqual(Path("maps").read_bytes(), b"fixture")  # Relative, from a fixture directory.
                os.chdir(self.root / "simproc")
                self.assertEqual(Path("self/maps").read_bytes(), b"fixture")
                self.assertEqual(Path("../proc/self/maps").read_bytes(), b"fixture")
            finally:
                os.chdir(old)
                os.close(descriptor)
            self.assertIs(guard["triggered"], False)
    def test_the_real_process_directory_is_refused_whatever_the_spelling_that_reaches_it(self):
        relative = os.path.relpath("/proc/self/maps", self.root)  # The way up to the root, then proc/self/maps.
        link = self.root / "link"
        link.symlink_to("/proc/self")
        with probe._holdout_scope() as guard:
            old = os.getcwd()
            os.chdir(self.root)
            try:
                attempts = {"absolute": "/proc/self/maps", "relative": relative, "dots": "../" + relative,
                            "through a link": "link/maps", "absolute link": f"{link}/maps",
                            "root": "/proc/self/root/proc/self/maps", "fd directory": "/proc/self/fd/../maps"}
                for label, name in attempts.items():
                    with self.subTest(name=label):
                        for read in (lambda: open(name, "rb"), lambda: os.open(name, os.O_RDONLY),
                                     lambda: Path(name).read_bytes(), lambda: os.stat(name)):
                            self.refused(read, guard)
                descriptor = os.open("/proc/self", os.O_RDONLY | os.O_DIRECTORY)
                try:
                    self.refused(lambda: os.open("maps", os.O_RDONLY, dir_fd=descriptor), guard)
                finally: os.close(descriptor)
            finally: os.chdir(old)
            self.assertTrue(os.listdir("/proc/self"))

class Round8Tests(ScopeTests):
    """The scope states and the stand-in table are private, and no stand-in hands out a raw class."""
    RAW = (struct.Struct, _io.BytesIO, _io.BufferedReader, _io.BufferedRandom, _io.BufferedRWPair, _io.FileIO,
           _pyio.FileIO, _pickle.PickleBuffer, _socket.socket)
    def names_raw(self, value):
        """The value is a raw class, or a descriptor owned by one (__objclass__), or a builtin bound to one."""
        return any(part is raw for raw in self.RAW
                   for part in (value, getattr(value, "__objclass__", None), getattr(value, "__self__", None)))
    def test_no_module_attribute_opens_closes_or_lists_the_scope_states(self):
        for name in ("_scopes", "_SCOPES", "_audit_hook", "_build_scope_runtime"):
            self.assertFalse(hasattr(probe, name), name)
        self.assertIs(probe._scope_active(), False)
        with probe._holdout_scope() as guard:
            self.assertIs(probe._scope_active(), True)  # A plain flag, not the list.
            for attempt in (lambda: probe._scope_active(guard), lambda: probe._scope_active(pop=True),
                            lambda: probe._scope_active(state=guard)):
                with self.assertRaises(TypeError): attempt()  # Nothing is pushed or popped through it.
            self.assertIs(probe._scope_active(), True)
            holders = [name for name, value in vars(probe).items() if name != "_AUDIT_STATE" and (value is guard or (
                isinstance(value, (list, tuple, set, frozenset, dict))
                and any(item is guard for item in (value.values() if isinstance(value, dict) else value))))]
            self.assertEqual(holders, [])  # Only the current state is a module attribute, never the list of them.
            self.assertIs(guard["triggered"], False)
        self.assertIs(probe._scope_active(), False)  # Closed by the exit, with nothing kept.
        self.assertIsNone(probe._AUDIT_STATE)
    def test_the_only_entries_of_the_scope_runtime_are_the_hook_the_refusal_and_the_scope(self):
        with self.assertRaises(probe.HoldoutGuardError) as outside:
            probe._reject_holdout()  # No scope is open: a plain error, and nothing is marked.
        self.assertNotIsInstance(outside.exception, PermissionError)
        with probe._holdout_scope() as guard:
            self.refused(probe._reject_holdout, guard)
            with probe._holdout_scope() as inner:  # A nested scope still opens and closes its own state.
                self.assertIsNot(inner, guard)
                self.assertIs(probe._AUDIT_STATE, inner)
            self.assertIs(probe._AUDIT_STATE, guard)
            self.assertIs(probe._scope_active(), True)
        self.assertIs(probe._scope_active(), False)
    def test_no_module_attribute_names_the_stand_in_table_or_a_raw_class(self):
        for name, value in vars(probe).items():
            with self.subTest(name=name):
                parts = [value]
                if isinstance(value, dict): parts += [part for pair in value.items() for part in pair]
                elif isinstance(value, (list, tuple, set, frozenset)): parts += list(value)
                self.assertEqual([part for part in parts if self.names_raw(part)], [])
        self.assertFalse(hasattr(probe, "_real"))
    def test_no_attribute_of_a_stand_in_names_a_raw_class_by_the_owner_of_a_descriptor(self):
        with probe._holdout_scope() as guard:
            stands = (struct.Struct, io.BytesIO, io.BufferedReader, io.BufferedRandom, io.BufferedRWPair, io.FileIO,
                      _socket.socket, pickle.PickleBuffer)
            for stand in stands:
                self.assertFalse(any(stand is raw for raw in self.RAW), stand)
                with self.subTest(stand=stand.__name__):
                    native = next(raw for raw in self.RAW if raw.__name__ == stand.__name__)
                    members = {name: getattr(stand, name, None) for name in dir(native)}
                    self.assertEqual([name for name, value in members.items() if self.names_raw(value)], [])
                    self.assertEqual([name for name, value in vars(stand).items() if self.names_raw(value)], [])
            for stand, name in ((struct.Struct, "size"), (io.BytesIO, "getvalue"), (_socket.socket, "family"),
                                (io.BytesIO, "closed"), (io.BufferedReader, "readinto"), (_socket.socket, "recv_into"),
                                (io.FileIO, "readinto"), (io.BytesIO, "__init__")):
                attribute = getattr(stand, name)
                self.assertIsNone(getattr(attribute, "__objclass__", None), name)
                self.assertFalse(self.names_raw(attribute), name)
            self.assertIsInstance(struct.Struct.size, property)  # A data descriptor stays one: a plain property.
            self.assertIsInstance(_socket.socket.family, property)
            self.assertIs(guard["triggered"], False)
    def test_what_a_stand_in_hands_out_still_works_on_its_instances(self):
        with probe._holdout_scope() as guard:
            packer = struct.Struct("<I")
            self.assertEqual((packer.size, packer.format, packer.pack(7)), (4, "<I", b"\x07\0\0\0"))
            self.assertEqual(struct.Struct.size.__get__(packer), 4)  # The wrapped descriptor reads the same value.
            self.assertEqual(struct.Struct.pack(packer, 9), b"\x09\0\0\0")
            buffer = bytearray(4)
            struct.Struct.pack_into(packer, buffer, 0, 5)  # An ordinary target is written through the class, too.
            self.assertEqual(bytes(buffer), b"\x05\0\0\0")
            stream = io.BytesIO(b"abcdef")
            self.assertEqual((io.BytesIO.getvalue(stream), io.BytesIO.read(stream, 2)), (b"abcdef", b"ab"))
            self.assertIs(io.BytesIO.closed.__get__(stream), False)
            io.BytesIO.close(stream)
            self.assertIs(stream.closed, True)
            first, second = socket.socketpair()
            with closing(first), closing(second): self.assertEqual(_socket.socket.family.__get__(first), first.family)
            for stand in (io.BytesIO, io.BufferedReader, io.FileIO, _socket.socket):
                self.assertTrue(callable(stand.__init__) and callable(stand.__new__))
            self.assertIs(guard["triggered"], False)
            target = (ctypes.c_char * 3)()  # The class level path is as guarded as the instance level one.
            self.refused(lambda: io.BytesIO.readinto(io.BytesIO(b"xyz"), target), guard)
            self.refused(lambda: struct.Struct.pack_into(packer, target, 0, 1), guard)

class Round10Tests(PointerFixture):
    """A hidden subclass, a symbol lookup, an address, a raw handle, a lowered state and a late clock."""
    RAW = Round8Tests.RAW
    MEMBERS = {"_flags_": 1, "_restype_": ctypes.c_int, "_argtypes_": ()}
    def test_a_metaclass_that_hides_its_subclasses_cannot_hide_a_pointer_class(self):
        real = ctypes._CFuncPtr
        class Hide(type(real)):
            def __subclasses__(cls): return []
        hidden = Hide("Hidden", (real,), self.MEMBERS)  # Made before the scope: wrapped at its entry.
        self.addCleanup(gc.collect)
        with self.assertRaises(PermissionError), probe._holdout_scope() as guard:
            deeper = Hide("Deeper", (hidden,), self.MEMBERS)  # In the scope, under the class that hides it.
            self.assertIs(guard["triggered"], False)
            self.assertNotIn(deeper, hidden.__subclasses__())
        self.assertIs(guard["triggered"], True)  # Found at the exit, whatever the metaclass says.
        with probe._holdout_scope() as guard:  # Wrapped now, as any class found at an entry: the next scope is clean.
            self.assertIs(guard["triggered"], False)
        self.assertEqual(self.pre(), os.getpid())
    def test_the_stand_in_of_the_pointer_class_has_no_raw_base_and_refuses_every_instance(self):
        real = ctypes._CFuncPtr
        with probe._holdout_scope() as guard:
            stand = ctypes._CFuncPtr
            self.assertEqual((stand.__bases__, stand.__base__, stand.__mro__[1:]), ((object,), object, (object,)))
            self.assertIsNot(stand, real)
            self.assertTrue(isinstance(self.pre, stand) and issubclass(type(self.pre), stand))
            self.assertTrue(issubclass(stand, stand) and not issubclass(int, stand))
            for make in (lambda: stand(), lambda: stand(self.target), lambda: stand(lambda: 0)):
                self.refused(make, guard)
        kind = type("Sub", (stand,), self.MEMBERS)
        self.assertTrue(issubclass(kind, real))
        with probe._holdout_scope() as guard:
            self.refused(lambda: type("Sub", (ctypes._CFuncPtr,), self.MEMBERS), guard)
            self.refused(lambda: kind(self.target), guard)
        self.assertEqual(ctypes._CFuncPtr, real)
    def check_product_symbols(self, guard):  # Product code reaches both through the handles held by the probe.
        self.assertTrue(all((ctypes.CDLL(None).renameat2, ctypes.CDLL(None)["prctl"], ctypes.CDLL(None).prctl)))
        self.assertGreaterEqual(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0), 0)
        self.assertIs(guard["triggered"], False)
    def frequent_gc(self):
        self.addCleanup(gc.set_threshold, *gc.get_threshold())
        gc.set_threshold(1, 1, 1)
    def test_cdll_under_automatic_collection(self):
        with probe._holdout_scope() as guard:
            self.frequent_gc()
            self.check_product_symbols(guard)
            self.assertTrue(gc.isenabled())
        self.assertIs(guard["triggered"], False)
    def test_ordinary_class_cannot_drop_a_union_under_automatic_collection(self):
        union = ctypes.Union
        with self.assertRaises(PermissionError), probe._holdout_scope() as guard:
            self.frequent_gc()
            class Ordinary:
                self.assertTrue(gc.isenabled())
                self.drop(union, ctypes.c_void_p, deferred=True)
        self.assertIs(guard["triggered"], True)
    def test_no_symbol_is_looked_up_in_a_scope_not_even_the_two_that_product_code_uses(self):
        handle = _ctypes.dlopen(None)
        with probe._holdout_scope() as guard: self.check_product_symbols(guard)
        for event in ("ctypes.dlsym", "ctypes.dlsym/handle"):
            for name in ("prctl", "renameat2", b"prctl", b"renameat2", "getpid", "open"):
                with self.subTest(event=event, name=name), probe._holdout_scope() as guard:
                    self.refused(lambda: sys.audit(event, handle, name), guard)
        with probe._holdout_scope() as guard: self.refused(lambda: _ctypes.dlsym(handle, "prctl"), guard)
        self.assertTrue(_ctypes.dlsym(handle, "prctl") and _ctypes.dlsym(handle, "getpid"))  # Outside: as before.
    def test_the_address_of_an_object_and_an_executable_mapping_are_refused(self):
        executable = mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC
        anonymous = mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS
        with probe._holdout_scope() as guard: self.refused(lambda: ctypes.addressof(ctypes.c_int()), guard)
        attempts = {"positional prot": lambda: mmap.mmap(-1, 4096, anonymous, executable),
                    "keyword prot": lambda: mmap.mmap(-1, 4096, prot=executable), "plain": lambda: mmap.mmap(-1, 4096),
                    "import_module": lambda: importlib.import_module("mmap"), "__import__": lambda: __import__("mmap")}
        for name, attempt in attempts.items():
            with self.subTest(attempt=name), probe._holdout_scope() as guard: self.refused(attempt, guard)
        with mmap.mmap(-1, 4096) as mapping:  # Both are back outside a scope.
            self.assertTrue(len(mapping) == 4096 and ctypes.addressof(ctypes.c_int(7)))
    def test_an_instance_of_a_stand_in_is_a_proxy_that_names_no_raw_class_and_no_stream(self):
        with probe._holdout_scope() as guard:
            objects = [struct.Struct("<I"), io.BytesIO(b"abcd"), _io.BytesIO(), io.BufferedReader(io.BytesIO(b"x")),
                       io.BufferedRWPair(io.BytesIO(b"x"), io.BytesIO()), io.FileIO(self.text), open(self.text, "rb"),
                       open(self.text, "rb", 0), open(self.text)]
            for obj in objects:
                kind = type(obj)
                with self.subTest(kind=kind.__qualname__):
                    self.assertEqual([base for base in kind.__mro__ if base in self.RAW or base.__module__ in (
                        "_io", "_struct", "_socket", "io", "struct")], [])
                    self.assertNotIn(kind.__bases__[0], self.RAW)
                    self.assertEqual(kind.__bases__[0].__bases__, (object,))
                    for name in ("_stream", "_backing", "_object", "__wrapped__"):
                        self.assertFalse(hasattr(obj, name), name)
                        self.assertRaises(AttributeError, object.__getattribute__, obj, name)
                    self.assertFalse(any(hasattr(getattr(obj, name), "__self__") for name in ("close", "fileno",
                                     "getvalue", "pack", "tell") if hasattr(obj, name)))
                    self.assertTrue(any(isinstance(obj, kind) for kind in (struct.Struct, io.IOBase)))
            packer, stream = objects[0], objects[1]
            self.assertEqual((packer.size, packer.pack(7), stream.read(2), stream.getvalue()),
                             (4, b"\7\0\0\0", b"ab", b"abcd"))
            self.assertIs(guard["triggered"], False)
            self.refused(lambda: packer.pack_into(self.pre, 0, 1), guard)
            self.refused(lambda: stream.readinto(self.pre), guard)
            for obj in objects:
                obj.close() if hasattr(obj, "close") else None
        self.assertEqual(self.pre(), os.getpid())
    def test_the_class_of_a_proxy_is_the_stand_in_and_never_a_raw_class(self):
        with probe._holdout_scope() as guard:
            with open(self.text, "rb") as stream, open(self.text, "rb", 0) as unbuffered, open(self.text) as text:
                made = {"open": stream, "buffer": text.buffer, "raw": stream.raw, "unbuffered": unbuffered,
                        "BytesIO": io.BytesIO(b"ab"), "Struct": struct.Struct("P"), "_io.BytesIO": _io.BytesIO()}
                expect = {"open": io.BufferedReader, "buffer": io.BufferedReader, "raw": io.FileIO,
                          "unbuffered": io.FileIO, "BytesIO": io.BytesIO, "Struct": struct.Struct,
                          "_io.BytesIO": io.BytesIO}
                for name, obj in made.items():
                    with self.subTest(name):
                        kind = obj.__class__
                        self.assertIs(kind, expect[name])
                        self.assertNotIn(kind, self.RAW)
                        self.assertEqual(kind.__bases__, (object,))
                        self.assertEqual([base for base in kind.__mro__ if base in self.RAW], [])
                        self.assertTrue(isinstance(obj, kind) and isinstance(obj, (io.IOBase, struct.Struct)))
                        for member in vars(kind).values():  # Whatever the class hands out has no raw owner.
                            self.assertNotIn(getattr(member, "__objclass__", None), self.RAW)
                        for member in ("readinto", "readinto1", "pack_into", "getvalue", "size"):
                            owner = getattr(getattr(kind, member, None), "__objclass__", None)
                            self.assertNotIn(owner, self.RAW)
                self.assertIsInstance(text, io.TextIOWrapper)
                self.assertNotIn(text.__class__, self.RAW)
                self.assertEqual(text.__class__.__bases__, (object,))
                self.assertFalse(isinstance(text, io.BufferedReader) or isinstance(stream, io.TextIOWrapper))
            self.refused(lambda: made["BytesIO"].readinto(self.pre), guard)
        self.assertEqual(self.pre(), os.getpid())
    def test_the_sockets_of_socketpair_refuse_ctypes_buffers_and_name_no_raw_class(self):
        with probe._holdout_scope() as guard:
            pairs = {"_socket.socketpair": _socket.socketpair, "socket.socketpair": socket.socketpair}
            for name, make in pairs.items():
                first, second = make()
                with closing(first), closing(second):
                    self.assertEqual([base for base in type(first).__mro__ if base in self.RAW], [])
                    self.assertFalse(hasattr(first, "_stream"))
                    for method, argument in (("recv_into", self.pre), ("recvfrom_into", self.pre),
                                             ("recvmsg_into", [self.pre]), ("recvmsg_into", UserList([self.pre]))):
                        with self.subTest(socketpair=name, method=method):
                            self.refused(lambda: getattr(first, method)(argument), guard)
                    self.assertTrue(first.fileno() >= 0 and second.fileno() >= 0)  # Still sockets, otherwise.
        with probe._holdout_scope() as guard:
            first, second = _socket.socketpair()
            with closing(first), closing(second):
                first.setblocking(False)
                with suppress(BlockingIOError):  # An ordinary buffer reaches the system call: nothing to read.
                    first.recv_into(bytearray(2))
            self.assertIs(guard["triggered"], False)
    def test_the_other_files_that_show_the_process_are_refused_and_fixtures_of_the_same_names_are_not(self):
        pid, tid = os.getpid(), threading.get_native_id()
        names = ["self/numa_maps", "self/map_files", "self/map_files/0-1", "self/stat", "self/stack", "self/wchan",
                 "thread-self/stat", f"{pid}/stat", f"{pid}/numa_maps", f"self/task/{tid}/stat",
                 f"{pid}/task/{tid}/wchan", f"{pid}/stack", "self/./stat", "self//stat", "self/../self/wchan"]
        for name in ("proc/self", "simproc/self"):
            (self.root / name).mkdir(parents=True)
            for file in ("stat", "stack", "wchan", "numa_maps"):
                (self.root / name / file).write_bytes(b"fixture")
        with probe._holdout_scope() as guard:
            for name in ("proc/self/stat", "simproc/self/stack", "proc/self/wchan"):
                self.assertEqual((self.root / name).read_bytes(), b"fixture")
            with open("/proc/self/status", "rb") as status, open("/proc/self/statm", "rb") as memory:
                self.assertTrue(status.read(4) and memory.read(1))  # What shows no layout stays readable.
            self.assertIs(guard["triggered"], False)
            for name in names:
                path = f"/proc/{name}"
                with self.subTest(path=path):
                    for opener in (lambda: open(path, "rb"), lambda: os.open(path, os.O_RDONLY),
                                   lambda: Path(path).read_bytes(), lambda: os.stat(path)):
                        self.refused(opener, guard)
    def test_the_hook_has_no_module_name_and_no_entry_of_the_state_can_be_lowered(self):
        self.assertFalse(hasattr(probe, "_audit"))
        mutations = (lambda g: g.__setitem__("triggered", False), lambda g: g.update(triggered=False),
                     lambda g: g.update({"directories": frozenset()}), lambda g: g.pop("triggered"),
                     lambda g: g.__delitem__("directories"), lambda g: g.clear(), lambda g: g.popitem(),
                     lambda g: g.setdefault("extra", 1), lambda g: g.__setitem__("directories", frozenset()),
                     lambda g: g.__ior__({"triggered": False}), lambda g: g.__setitem__("extra", True))
        for number, mutate in enumerate(mutations):
            with self.subTest(mutation=number), probe._holdout_scope() as guard:  # A clean state: the change trips it.
                self.assertIs(guard["triggered"], False)
                self.assertIsInstance(guard["directories"], frozenset)
                self.refused(lambda: mutate(guard), guard)
            self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:  # Not a dict: a dict method cannot reach the entries behind it.
            self.assertNotIsInstance(guard, dict)
            for call in (lambda: dict.__setitem__(guard, "directories", frozenset()),
                         lambda: dict.update(guard, triggered=False), lambda: dict.clear(guard)):
                self.assertRaises(TypeError, call)
            self.assertIs(guard.get("triggered"), False)
            self.assertEqual((dict(guard)["triggered"], dict(guard.items())["triggered"]), (False, False))
            with suppress(PermissionError): open("models/fit/x")
            self.assertEqual((guard["triggered"], guard.get("triggered"), dict(guard)["triggered"]), (True,) * 3)
            self.assertEqual([guard.get("directories"), dict(guard)["directories"]], [guard["directories"]] * 2)
            self.assertTrue(guard["directories"])
            self.refused(lambda: open("models/fit/x"), guard)  # The directories are still guarded.
        self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:  # Calling __init__ again must not empty the entries.
            before = (dict(guard), dict(guard.items()), guard.get("directories"))
            self.refused(lambda: guard.__init__(), guard)
            self.assertEqual((dict(guard), dict(guard.items()), guard.get("directories")), (
                {**before[0], "triggered": True}, {**before[1], "triggered": True}, before[2]))
            self.assertTrue(guard["directories"])
        self.assertIs(guard["triggered"], True)
        with probe._holdout_scope() as guard:  # Control: nothing is marked by reading and by leaving it alone.
            self.assertIs(guard["triggered"], False)
        guard["triggered"] = False  # A closed state is a plain record again.
    def test_the_probe_stands_in_for_main_only_when_it_is_the_probe(self):
        other = types.ModuleType("__main__")
        other.__file__ = str(ROOT / "other_main.py")
        for module, sheltered in ((probe, True), (other, False)):  # As a script, the probe's globals are __main__.
            with patch.dict(sys.modules, {"__main__": module}):
                self.assertIs("__main__" in probe._local_modules(ROOT), sheltered)
    def test_the_case_time_is_measured_around_the_candidate_alone(self):
        @contextmanager
        def slow_exit(roots=None):
            yield {"triggered": False}
            time.sleep(0.4)  # A teardown on a busy machine: longer than the case budget.

        def run(case):
            with (patch.object(probe, "_CASES", (case,)), patch.object(probe, "_CASE_IMPORTS", nullcontext),
                  patch.object(probe, "_holdout_scope", slow_exit)):
                return probe._run_case(0)

        self.assertEqual(run(probe.Case("t", "quick", 0, lambda: 0, (), 0.25)), ("pass", None))
        outcome, result = run(probe.Case("t", "slow", 0, lambda: time.sleep(0.6) or 0, (), 0.25))
        self.assertEqual((outcome, result["error"]), ("survived", "elapsed time exceeded case budget"))
