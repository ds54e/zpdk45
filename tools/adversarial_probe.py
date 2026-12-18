#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pre-review contract checks with deterministic mutation and an isolated input set. A target exports probe_spec() or
names a factory with MODULE:SYMBOL. ProbeSpec.nominal_fn builds a fixture that must verify with status 0. Each mutant in
the ordered mappings edits a copy or returns a replacement. verify_fn returns an exact integer status or a
ContractResult. A spec may supply json_loader for hostile JSON. Declare inputs with --fixture, factory.fixture_paths
before the factory runs, or spec.fixture_paths before fixtures run. Paths must stay within --root and avoid symlinks.
Targets run from a filtered source tree under a Python audit guard that refuses process launches."""
from pathlib import Path, PurePosixPath
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()
import _imp, _io, _pyio, argparse, builtins, gc, importlib, importlib.machinery, importlib.util, io, json
import logging, multiprocessing, os, re, shutil, signal, subprocess, threading, time, tomllib, unittest, weakref
import tarfile, traceback  # Define ExFileObject over BufferedReader before the scope replaces that base.
from collections.abc import Mapping, MutableMapping
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, chdir, contextmanager, nullcontext, redirect_stdout, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from errno import EBADF, EINVAL, ENOENT, ENOTDIR
from fnmatch import fnmatchcase
from hashlib import sha256
from itertools import islice, product
from operator import index
from stat import S_ISDIR
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import CellType, FunctionType, prepare_class
from urllib.parse import unquote_to_bytes
from unittest.mock import patch
from checks import contract_core as core
from checks.common import job_budget
ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_HOLDOUT_PATHS = (
    "models/fit", "models/targets", "holdout", "unseen", "thkox-ac-holdout", "private-fit")
HOLDOUT_TRIGGER = "holdout_guard_triggered"
# C extensions that read files without a Python-level "open" audit event; mmap also maps code that a pointer could run.
BLOCKED_MODULES = frozenset({"posix", "readline", "sqlite3", "_sqlite3", "dbm", "_dbm", "_gdbm", "_posixsubprocess",
                             "_ctypes", "mmap"})
_REPLACED_MODULES = BLOCKED_MODULES - {"_ctypes"}  # _ctypes is refused as an import only: ctypes has native guards.
CTYPES_SYMBOLS = frozenset({"renameat2", "prctl"})  # The only libc symbols that product code resolves.
_CDLL_ATTRIBUTES = frozenset({"_name", "_handle"})
# CPython audit event -> (path argument index, dir_fd argument index or None) for each path.
AUDIT_PATHS = {
    "open": ((0, None),), "os.chdir": ((0, None),), "os.truncate": ((0, None),),
    "os.listdir": ((0, None),), "os.scandir": ((0, None),),
    "os.remove": ((0, 1),), "os.rmdir": ((0, 1),), "os.mkdir": ((0, 2),), "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),), "os.utime": ((0, 3),), "os.symlink": ((1, 2),),  # The target is checked in _audit.
    "os.link": ((0, 2), (1, 3)), "os.rename": ((0, 2), (1, 3)),
    "os.mkfifo": ((0, 2),), "os.mknod": ((0, 3),), "sqlite3.connect": ((0, None),),
}
PROCESS_LAUNCHES = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty",
                    "pty.spawn"}
_AUDIT_STATE = None
_IMPORT_MODULE, _IMPORT, _BUILD_CLASS = importlib.import_module, builtins.__import__, builtins.__build_class__
_CREATE_BUILTIN, _SPEC_FROM_FILE = _imp.create_builtin, importlib.util.spec_from_file_location
_IO_OPEN, _MEMORYVIEW = io.open, builtins.memoryview
_GC_GET_OBJECTS, _GC_GET_STATS, _GC_CALLBACKS = gc.get_objects, gc.get_stats, gc.callbacks  # Keep the actual list.
_GC_ISENABLED, _GC_DISABLE, _GC_ENABLE = gc.isenabled, gc.disable, gc.enable
_GC_LOCK, _GC_PAUSES, _GC_THRESHOLD, _GC_SET_THRESHOLD = threading.RLock(), set(), gc.get_threshold, gc.set_threshold
_RENAME_LOCK = threading.RLock()  # Serializes the loan of the renameat2 address with the swap and restore of pointers.
_OS_OPEN, _OS_STAT, _OS_READLINK, _OS_ACCESS = os.open, os.stat, os.readlink, os.access
_OPEN_DIR_FD_UNSET = object()  # No guarded os.open call is running: an os.open event came from an unwrapped copy.
_OPEN_DIR_FD = ContextVar("probe_open_dir_fd", default=_OPEN_DIR_FD_UNSET)
_EXTENSION_SUFFIXES = tuple(importlib.machinery.EXTENSION_SUFFIXES)
_BUILTIN_NAMES = BLOCKED_MODULES | {"os", "_io"}  # A fresh copy of these has no guarded functions.
_SQLITE_NAME_TYPES = (str, bytes, PurePosixPath, type(Path()))  # Concrete types: no subclass attribute lookup.
_MISSING, _AT_FDCWD = object(), -100
_LOCAL_HYGIENE_DIRS = frozenset({"build", "logs", "reviews"})
_VOCABULARY_SUITE = "de" "v.tests.test_release_vocabulary"
_VOCABULARY_PATH = Path(*_VOCABULARY_SUITE.split(".")).with_suffix(".py")
_VOCABULARY_EXCLUDED = _VOCABULARY_SUITE + ".ReleaseVocabularyTests.test_generated_symbols_use_plain_labels"
class HoldoutGuardError(RuntimeError):
    """A probe attempted to use an input outside the Rule 5 boundary."""
class _HoldoutPermissionError(HoldoutGuardError, PermissionError):
    """Keep the probe's error contract for denied system calls."""
def _forbidden(value):
    text = os.fsdecode(value).casefold().replace("\\", "/")
    text = re.sub(r"/+", "/", text)
    text = re.sub(r"/(?:\./)+", "/", text)
    text = re.sub(r"\bmodels\.(fit|targets)(?=\.|/|:|$)", r"models/\1", text)
    # Where a process shows its layout (what a pointer overwrite needs), anchored at the root: a name is resolved first.
    process = (r"/proc/(?:self|thread-self|\d+)/(?:task/\d+/)?(?:s?maps|smaps_rollup|mem|syscall|auxv|pagemap|"
               r"numa_maps|map_files|stat|stack|wchan)(?:/|$)")
    return bool(re.match(process, text)) or any(fragment in text for fragment in FORBIDDEN_HOLDOUT_PATHS)
def _check_name(value): _forbidden(value) and _reject_holdout()
def assert_no_holdout_access(value, *, root=None):
    """Check a raw name without lookup, or resolve a path one guarded component at a time."""
    value = os.fsdecode(value)
    _check_name(value)
    if root is None: return None
    path = Path(root).absolute() / value
    _check_name(path)
    resolved = Path(os.sep)  # Linux treats / and // as the same root, including in symlink targets.
    pending, links = list(reversed(path.parts[1:])), 0
    while pending:
        part = pending.pop()
        if part == "..":
            resolved = resolved.parent
            continue
        candidate = resolved / part
        _check_name(candidate)
        try: target = Path(_OS_READLINK(candidate))
        except OSError as error:
            if error.errno not in (EINVAL, ENOENT, ENOTDIR): raise
            resolved = candidate
            continue
        _check_name(target)
        links += 1
        if links > 40: raise ValueError("too many symbolic links in input path")
        if target.is_absolute():
            resolved = Path(os.sep)
            pending.extend(reversed(target.parts[1:]))
        else: pending.extend(reversed(target.parts))
    return resolved
def _check_popen_paths(executable, arguments, cwd, _env):
    root = Path.cwd()
    if cwd is not None: root = assert_no_holdout_access(cwd, root=root)
    if isinstance(arguments, (str, bytes, os.PathLike)): arguments = (arguments,)
    for path in (executable, *arguments):
        if isinstance(path, (str, bytes, os.PathLike)): assert_no_holdout_access(path, root=root)
def _descriptor_path(fd):
    try: target = Path(_OS_READLINK(f"/proc/self/fd/{fd}"))
    except OSError: _reject_holdout()  # A live fd whose path cannot be checked must fail closed.
    return target if target.is_absolute() else None  # Pipes and sockets have no filesystem path.
def _checked_descriptor_path(fd):
    try: opened = os.fstat(fd)
    except OSError as error:
        if error.errno == EBADF: return None  # Preserve the caller's invalid-fd error.
        raise
    target = _descriptor_path(fd)
    if target is not None: _check_name(target)
    if S_ISDIR(opened.st_mode):
        for directory in _AUDIT_STATE["directories"]:
            try: protected = _OS_STAT(directory)
            except (FileNotFoundError, NotADirectoryError): continue
            if os.path.samestat(opened, protected): _reject_holdout()
    return target
def _normalize_descriptor(path, *, native_io=False):  # POSIX: str/bytes, then __index__, then __fspath__.
    if not native_io and isinstance(path, (str, bytes)): return path
    if not hasattr(type(path), "__index__"): return path
    try: return index(path)
    except TypeError:
        if not native_io: raise
        return os.fspath(path)
def _check_audit_path(path, *, dir_fd=None, base=None):
    path = _normalize_descriptor(path)
    if isinstance(path, int): return _checked_descriptor_path(path)
    elif isinstance(path, (str, bytes, os.PathLike)):
        path = os.fsdecode(path)
        if dir_fd is not None and not os.path.isabs(path): base = _checked_descriptor_path(index(dir_fd))
        resolved = assert_no_holdout_access(path, root=base or Path.cwd())
        if resolved in _AUDIT_STATE["directories"]: _reject_holdout()
        return resolved
def _guarded_fd_operation(operation):  # Convert once: a stateful __index__ then gives one descriptor.
    def guarded(path=None, *args, **kwargs): return operation(_normalize_descriptor(path), *args, **kwargs)
    return guarded
def _guarded_open(path, flags, mode=0o777, *, dir_fd=None):  # The "open" audit event omits dir_fd.
    path, dir_fd = os.fspath(path), None if dir_fd is None else index(dir_fd)
    token = _OPEN_DIR_FD.set(dir_fd)
    try: fd = _OS_OPEN(path, flags, mode, dir_fd=dir_fd)
    finally: _OPEN_DIR_FD.reset(token)
    return _checked_open_fd(fd)
def _checked_open_fd(fd):
    try:
        if _AUDIT_STATE is not None: _check_audit_path(fd)  # The object actually opened, not the name.
        return fd
    except BaseException:
        os.close(fd)
        raise
def _guarded_opener(opener):  # The open audit event precedes the callback and only names the requested file.
    if opener is None: return None
    def checked(path, flags):
        fd = opener(path, flags)
        return _checked_open_fd(fd) if isinstance(fd, int) else fd
    return checked
def _guarded_io_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None):
    file = _normalize_descriptor(file, native_io=True)
    return _guard_io(_IO_OPEN(file, mode, buffering, encoding, errors, newline, closefd, _guarded_opener(opener)))
def _is_cdata(value):  # A ctypes object (a writable buffer: a pointer changes unseen) or a list of them (os.readv).
    kind = _NATIVE["data"] or ()
    return isinstance(value, kind) or (type(value) in (list, tuple) and any(isinstance(part, kind) for part in value))
class _CallKey: __slots__ = ("__weakref__",)
_IMPLEMENTATIONS = weakref.WeakKeyDictionary()
def _isolated(function, name=None):
    # Keep only an opaque key and built-ins in the public closure. The hook performs the call.
    key, emit, base = _CallKey(), sys.audit, BaseException
    _IMPLEMENTATIONS[key] = function
    def stub(*args, **kwargs):
        result = []
        try: emit("zpdk45.probe.call", key, args, kwargs, result)
        except base as error:
            base.__traceback__.__set__(error, None)  # Bare raise keeps the edit, including removal of stub.
            raise
        return result[0]
    return FunctionType(stub.__code__, {}, name or function.__name__, None, stub.__closure__)
def _refuse_cdata(function, vector=False):  # A writer: no ctypes object among the arguments; a buffer list is copied.
    def guarded(*args, **kwargs):
        if _scope_active():  # Not _AUDIT_STATE: code in the scope can reset that.
            if vector and len(args) > 1 and not _is_cdata(args[1]): args = (args[0], tuple(args[1]), *args[2:])
            if any(map(_is_cdata, (*args, *kwargs.values()))): _reject_holdout()
        return function(*args, **kwargs)
    return _isolated(guarded, getattr(function, "__name__", "guarded"))  # With no globals to reach the probe through.
def _stand_ins():  # The classes behind the stand-ins, and every object behind a proxy, stay in this closure.
    table, proxies, stands, backing = {}, {}, {}, weakref.WeakKeyDictionary()  # Stand-in -> (native, hidden) class.
    def unwrap(value): return backing[value] if isinstance(value, Handle) else value  # A proxy gives its object.
    def call(function, *args, **kw): return function(*map(unwrap, args), **{k: unwrap(v) for k, v in kw.items()})
    def writer(function, vector=False): return _refuse_cdata(lambda *args, **kw: call(function, *args, **kw), vector)
    def clean(value):  # A native descriptor names its raw class (__objclass__): hand out Python code that uses it.
        if getattr(value, "__objclass__", None) is None and not isinstance(getattr(value, "__self__", None), type):
            return value
        if hasattr(type(value), "__set__"):  # A data descriptor (Struct.size, socket.family) stays a property.
            return property(lambda self: value.__get__(unwrap(self)), lambda self, to: value.__set__(unwrap(self), to))
        function = lambda *args, **kw: call(value, *args, **kw)
        function.__name__ = function.__qualname__ = getattr(value, "__name__", "method")
        return function
    class Kind(type):  # A stand-in has the bases (object,): no raw class shows through __bases__.
        def __new__(mcls, name, bases, members):
            if bases == (object,): return super().__new__(mcls, name, bases, members)
            if _scope_active(): _reject_holdout()
            return type(name, tuple(table[base][1] if base in table else base for base in bases), members)
        def __getattr__(cls, name):
            if cls not in table: raise AttributeError(name)
            return clean(getattr(table[cls][1], name))
        def __instancecheck__(cls, value):  # A proxy answers for the class it stands for, not by __class__.
            return issubclass(table[type(value)][0] if type(value) in table else type(value), table[cls][0])
        def __subclasscheck__(cls, subclass): return issubclass(table[subclass][0] if subclass in table else subclass,
                                                                table[cls][0])
    class Handle:  # What a stand-in or open() makes. It holds no object and no method of one: only `backing` does.
        __slots__ = ("__weakref__",)
        __class__ = property(lambda self: stands.get(table[type(self)][0], table[type(self)][0]))  # Not a raw class.
        __setattr__ = lambda self, name, value: setattr(backing[self], name, value)
        __repr__ = lambda self: repr(backing[self])
        __enter__ = lambda self: [backing[self].__enter__(), self][1]
        __exit__ = lambda self, *exc: backing[self].__exit__(*exc)
        __iter__ = lambda self: [iter(backing[self]), self][1]
        __next__ = lambda self: next(backing[self])
        def __getattr__(self, name):  # A method is a function that holds the bound one; the layers below are guarded.
            value = getattr(backing[self], name)
            if not callable(value): return layer(value) if name in ("buffer", "raw") else value
            return lambda *args, **kw: (layer if name == "detach" else lambda result: result)(call(value, *args, **kw))
    def layer(value): return dress(value) if isinstance(value, io.IOBase) and not isinstance(value, Handle) else value
    def dress(obj, native=None):  # A proxy: a class per class of object, so hasattr and issubclass answer as for it.
        kind = type(obj)
        if kind not in proxies:  # Its writers hold the proxy, so a bound one keeps the object alive.
            names = ("readinto", "readinto1", "recv_into", "recvfrom_into", "recvmsg_into", "pack_into")
            proxies[kind] = type("Proxy", (Handle,), {"__slots__": (), **{
                name: writer(getattr(kind, name), name == "recvmsg_into") for name in names if hasattr(kind, name)}})
            table[proxies[kind]] = native or kind, None
        proxy = object.__new__(proxies[kind])
        backing[proxy] = obj
        return proxy
    def make(cls, *names, **members):  # Instances of a class whose writers refuse a ctypes buffer.
        guards = {name: writer(getattr(cls, name), name == "recvmsg_into") for name in names if hasattr(cls, name)}
        proxied = cls.__flags__ & 1 << 10  # Without it (PickleBuffer): a checking factory.
        impl = type(cls.__name__, (cls,), {"__module__": cls.__module__, **guards, **members}) if proxied else (
            writer(cls))
        make_one = lambda self, *args, **kw: dress(call(impl, *args, **kw), cls) if proxied else impl(*args, **kw)
        stand = Kind(cls.__name__, (object,), {"__module__": cls.__module__, "__init__": clean(impl.__init__),
                                               "__new__": make_one})
        table[stand] = cls, impl
        if not isinstance(cls.__init__, FunctionType): stands[cls] = stand  # A class written in Python is no raw class.
        for kind in (io.IOBase, io.RawIOBase, io.BufferedIOBase, io.TextIOBase):
            issubclass(cls, kind) and kind.register(stand)
        return stand
    return make, dress
_guarded_buffer_class, _guard_io = _stand_ins()
def _buffer_guards(ctypes):  # Per module, what writes into a caller's buffer (pure Python classes reach memoryview).
    make, mod = _guarded_buffer_class, _IMPORT_MODULE
    struct, native, pickle, socket, raw = mod("struct"), mod("_struct"), mod("_pickle"), mod("socket"), mod("_socket")
    receivers, vectors = ("recv_into", "recvfrom_into", "recvmsg_into"), ("readv", "preadv", "recvmsg_into")
    packing = {"pack_into": _refuse_cdata(struct.pack_into), "Struct": make(struct.Struct, "pack_into")}
    reading = {name: make(getattr(_io, name), "readinto", "readinto1") for name in (
        "BytesIO", "BufferedReader", "BufferedRandom", "BufferedRWPair", "BufferedWriter", "TextIOWrapper")}
    reading["FileIO"] = _guarded_file_io(_io.FileIO, native_io=True)
    sockets = {name: _dressed(getattr(socket, name)) for name in ("socketpair", "fromfd") if hasattr(socket, name)}
    found = {struct: packing, native: packing, io: reading, _io: reading, socket: sockets,
             raw: {"socket": make(raw.socket, *receivers), "socketpair": _dressed(raw.socketpair)},
             ctypes: {"_CFuncPtr": _function_stand_in(ctypes)}, _pyio: {"FileIO": _guarded_file_io(_pyio.FileIO)}}
    found[mod("pickle")] = found[pickle] = {"PickleBuffer": make(pickle.PickleBuffer)}
    for module, names in ((os, vectors[:2]), (mod("posix"), vectors[:2]), (mod("fcntl"), ("ioctl",)),
                          (socket.socket, receivers)):
        found[module] = {name: _refuse_cdata(getattr(module, name), vector=name in vectors)
                         for name in names if hasattr(module, name)}
    return found
def _dressed(function):  # The sockets that socketpair and fromfd make refuse a ctypes buffer, too.
    return _isolated(lambda *args, **kwargs: (lambda made: tuple(map(_guard_io, made)) if type(made) is tuple
                                              else _guard_io(made))(function(*args, **kwargs)), function.__name__)
def _guarded_file_io(cls, *, native_io=False):
    def init(self, file, mode="r", closefd=True, opener=None):
        if native_io: file = _normalize_descriptor(file, native_io=True)
        if isinstance(file, int) and _AUDIT_STATE is not None: _check_audit_path(file)
        cls.__init__(self, file, mode, closefd, _guarded_opener(opener))
    return _guarded_buffer_class(cls, "readinto", __init__=init)
def _guarded_stat(path, *, dir_fd=None, follow_symlinks=True):
    path = _normalize_descriptor(path)
    if isinstance(path, os.PathLike): path = os.fspath(path)
    if dir_fd is not None: dir_fd = index(dir_fd)
    if _AUDIT_STATE is not None: _check_audit_path(path, dir_fd=dir_fd)
    return _OS_STAT(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
def _guarded_lstat(path, *, dir_fd=None): return _guarded_stat(path, dir_fd=dir_fd, follow_symlinks=False)
def _guarded_readlink(path, *, dir_fd=None):
    path, dir_fd = os.fspath(path), None if dir_fd is None else index(dir_fd)
    if _AUDIT_STATE is not None: _check_audit_path(path, dir_fd=dir_fd)
    return _OS_READLINK(path, dir_fd=dir_fd)
def _guarded_access(path, mode, *, dir_fd=None, effective_ids=False, follow_symlinks=True):
    path, dir_fd = os.fspath(path), None if dir_fd is None else index(dir_fd)
    if _AUDIT_STATE is not None: _check_audit_path(path, dir_fd=dir_fd)
    return _OS_ACCESS(path, mode, dir_fd=dir_fd, effective_ids=effective_ids, follow_symlinks=follow_symlinks)
def _guarded_node(create):  # CPython 3.12 emits no audit event for mkfifo or mknod.
    def guarded(path, *args, dir_fd=None, **kwargs):
        path, dir_fd = os.fspath(path), None if dir_fd is None else index(dir_fd)
        if _AUDIT_STATE is not None: _check_audit_path(path, dir_fd=dir_fd)
        return create(path, *args, dir_fd=dir_fd, **kwargs)
    return guarded
def _check_import(name):
    if name.partition(".")[0] in BLOCKED_MODULES: _reject_holdout()
    _check_name(name)
def _sqlite_paths(database):
    """Every file name that SQLite may open: a "file:" spelling is checked as a name and as a URI (the event has no
    "uri" flag). Only concrete str, bytes and path types are accepted: a subclass could convert differently in SQLite.
    Names stay bytes until after percent decoding, because a Linux file name need not be UTF-8."""
    if type(database) not in _SQLITE_NAME_TYPES:
        if isinstance(database, (str, bytes, os.PathLike)): _reject_holdout()
        return [database]
    raw = os.fsencode(database)
    _check_name(raw)  # The raw spelling is also checked.
    names = [os.fsdecode(raw)]
    if raw[:len("file:")].lower() == b"file:":
        raw = re.split(rb"[?#]", raw[len("file:"):], maxsplit=1)[0]
        if raw.startswith(b"//"):  # An authority such as file://localhost/path or file:///path.
            raw = b"/" + raw[2:].partition(b"/")[2]
        names.append(os.fsdecode(unquote_to_bytes(raw).partition(b"\0")[0]))
    return names
def _ctypes_symbol(name): return os.fsdecode(name) if isinstance(name, (str, bytes)) else None
@_isolated
def _guarded_cdll_getattribute(self, name):  # A handle made before the scope caches its symbols: no dlsym event.
    if (_AUDIT_STATE is not None and name not in CTYPES_SYMBOLS and name not in _CDLL_ATTRIBUTES
            and not (name.startswith("_") and name.endswith("_"))):  # Dunders and _func_flags_ style class settings.
        _reject_holdout()
    if _AUDIT_STATE is not None and _NATIVE["fields"] is not None: _check_layouts()
    if _NATIVE["depth"]: _guard_function_classes()
    if _AUDIT_STATE is not None and name == "renameat2" and _NATIVE["rename"] is not None: return _guarded_renameat2
    if _AUDIT_STATE is not None and name == "prctl" and _NATIVE["prctl"] is not None: return _guarded_prctl
    return object.__getattribute__(self, name)
@_isolated
def _guarded_cdll_getitem(self, name):  # lib[name] is lib.name for a str (guarded there), and nothing else.
    if type(name) is not str or name not in CTYPES_SYMBOLS: _reject_holdout()
    if name == "renameat2" and _NATIVE["rename"] is None: raise AttributeError(name)
    return getattr(self, name)
def _native_name(value):  # Return the bytes C reads from a str, bytes, c_char_p or char array, else fail closed.
    if isinstance(value, (_ctypes_module().c_char_p, _ctypes_module().Array)): value = getattr(value, "value", None)
    if type(value) is str: value = os.fsencode(value)
    if type(value) is not bytes: _reject_holdout()
    _check_name(value)  # Also the bytes after a NUL, which C ignores.
    return value.partition(b"\0")[0]
@_isolated
def _guarded_renameat2(*args):  # Decode both names once and check them before the native call.
    try:
        if len(args) != 5: raise TypeError("renameat2 takes five arguments")
        old_fd, new_fd, flags = index(args[0]), index(args[2]), index(args[4])
        old, new = _native_name(args[1]), _native_name(args[3])
    except (TypeError, ValueError, OverflowError): _reject_holdout()
    if _AUDIT_STATE is not None:
        for fd, name in ((old_fd, old), (new_fd, new)): _check_audit_path(name, dir_fd=None if fd == _AT_FDCWD else fd)
    return _lend("rename", old_fd, old, new_fd, new, flags)  # The checked values are passed, not the arguments.
@_isolated
def _guarded_prctl(*args):  # Five integers as unsigned longs. Ignore argtypes and restype.
    try:
        if len(args) != 5: raise TypeError("prctl takes five arguments")
        values = [index(value) for value in args]
    except (TypeError, ValueError, OverflowError): _reject_holdout()
    return _lend("prctl", *values)
def _lend(key, *args):  # The handle's real address is reachable only for this one call.
    function, address = _NATIVE[key], _NATIVE[key + "_addr"]
    with _RENAME_LOCK:  # One loan at a time, so no loan reads another's lent address as the one to put back.
        errcheck = _NATIVE["base"].errcheck.__get__(function)
        try:
            _set_errcheck(function, None)
            _set_native_address(function, address)
            return _NATIVE["call"](function, *args)
        finally:  # In a scope always the stub, never a value read on entry; outside one the real address stays.
            inside = _NATIVE["depth"] > 0
            _set_native_address(function, _native_address(_NATIVE["stub"]) if inside else address)
            _set_errcheck(function, _blocked_native_errcheck if inside else errcheck)
@_isolated
def _blocked_call(*args, **kwargs): _reject_holdout()
_blocked_call._probe_blocked = True  # A copy imported in a target view is already under the runner's audit hook.
class _Blocked: __call__ = __getattr__ = __getitem__ = staticmethod(_blocked_call)  # Any use of it is refused.
# Native calls have no audit event. Save class slots and swap live pointers for refusing stubs until outer exit.
_NATIVE = dict.fromkeys(("base", "call", "data", "fields", "prctl", "prctl_addr", "rename", "rename_addr", "stub"))
_NATIVE.update(allowed=frozenset(), checked=[], depth=0, layouts=(), saved={}, stand_ins={}, swapped=[], buffers={})
def _native_address(function): return int.from_bytes(_MEMORYVIEW(function).tobytes(), sys.byteorder)  # No audit event.
def _set_native_address(function, address):  # Through the buffer: from_buffer would raise a ctypes.cdata event.
    view = _MEMORYVIEW(function).cast("B")
    view[:] = address.to_bytes(len(view), sys.byteorder)
def _set_errcheck(pointer, errcheck):  # Through the C descriptor, as a subclass may shadow errcheck.
    slot = _NATIVE["base"].errcheck
    if errcheck is None: slot.__delete__(pointer)
    else: slot.__set__(pointer, errcheck)
def _ctypes_module(): return _IMPORT_MODULE("ctypes")
def _native_call_guard(cls, previous):
    def guarded(self, *args, **kwargs):
        if _AUDIT_STATE is not None:  # No pointer runs in a scope, but one that was prctl's goes through the loan.
            if not any(item[0] is self and item[1] == _NATIVE["prctl_addr"] for item in _NATIVE["swapped"]):
                _reject_holdout()
            return _guarded_prctl(*args, **kwargs)
        return super(cls, self).__call__(*args, **kwargs) if previous is _MISSING else previous(self, *args, **kwargs)
    return _isolated(guarded)
def _native_new_guard(cls, previous):
    def guarded(klass, *args, **kwargs):  # A scope makes no pointer: not from a callback, null, address or lookup.
        if _AUDIT_STATE is not None: _reject_holdout()
        return (super(cls, klass).__new__(klass, *args, **kwargs) if previous is _MISSING
                else previous.__get__(None, klass)(klass, *args, **kwargs))
    return staticmethod(_isolated(guarded))
def _guard_function_class(cls, strict=False):
    with _GC_LOCK if type(cls) is type(_NATIVE["base"]) else nullcontext():  # Never lock across custom metaclass hooks.
        if cls in _NATIVE["saved"]: return
        if strict and not any(build.matches(cls) for build in tuple(_GC_PAUSES)): _reject_holdout()
        call, new = cls.__dict__.get("__call__", _MISSING), cls.__dict__.get("__new__", _MISSING)
        _NATIVE["saved"][cls] = call, new
        type.__setattr__(cls, "__call__", _native_call_guard(cls, call))
        type.__setattr__(cls, "__new__", _native_new_guard(cls, new))
def _descendants(*roots):  # A metaclass may hide subclasses. Use type directly for both pointers and layouts.
    stack, seen = list(roots), {}
    while stack:
        for cls in type.__subclasses__(stack.pop()):
            if id(cls) not in seen: seen[id(cls)] = cls; stack.append(cls); yield cls
def _guard_function_classes(strict=False):
    for cls in _descendants(_NATIVE["base"]): _guard_function_class(cls, strict)
def _blocked_native_stub():  # The function that a swapped pointer reaches: the real C function is never called.
    if _AUDIT_STATE is not None: _AUDIT_STATE["triggered"] = True
    return -1
@_isolated
def _blocked_native_errcheck(result, function, arguments): _reject_holdout()
def _redirect_native_pointer(pointer, address):  # The C descriptor errcheck: a subclass may shadow it read-only.
    stub_address, slot = _native_address(_NATIVE["stub"]), _NATIVE["base"].errcheck
    if address in _NATIVE["allowed"] or address == stub_address: return
    entry = [pointer, address, slot.__get__(pointer), True]
    _NATIVE["swapped"].append(entry)
    _set_native_address(pointer, stub_address)  # Redirected even if the refusing hook cannot be installed.
    try: slot.__set__(pointer, _blocked_native_errcheck)
    except (AttributeError, TypeError, ValueError): entry[3] = False
def _swap_native_pointers():  # A pointer is found wherever cached; addresses are read before writes.
    with _RENAME_LOCK:  # No loan of the renameat2 address is half done while the addresses are read.
        handles = [handle for handle in (_NATIVE["rename"], _NATIVE["prctl"]) if handle is not None]  # Listed or not.
        pointers = handles + [item for item in _GC_GET_OBJECTS() if all(item is not handle for handle in handles)]
        found = [(pointer, _native_address(pointer)) for pointer in pointers
                 if issubclass(type(pointer), _NATIVE["base"]) and pointer is not _NATIVE["stub"]]
        for pointer, address in found: _redirect_native_pointer(pointer, address)
def _restore_native_pointers(restore):
    with _RENAME_LOCK:
        swapped = _NATIVE["swapped"]
        for i in reversed(range(len(swapped))):
            pointer, address, errcheck, _ = swapped[i]
            restored = restore(_set_native_address, pointer, address)
            if restore(_set_errcheck, pointer, errcheck) and restored: del swapped[i]
@contextmanager
def _retry_restores():  # Retry writes in place so the first view restores last. Report errors after all attempts.
    failure = None
    def restore(write, *args):
        nonlocal failure
        for attempt in range(2):
            try: write(*args)
            except BaseException as error:
                if attempt or failure is None: failure = error
            else: return True
        return False
    yield restore
    if failure is not None: raise failure
def _restore_native_guards():
    with _retry_restores() as restore:
        restore(list.__setitem__, _GC_CALLBACKS, slice(None), [h for h in _GC_CALLBACKS if h is not _gc_layout_check])
        restore(_restore_native_pointers, restore)
        _NATIVE["fields"] = None
        for cls, (call, new) in _NATIVE["saved"].items():
            for name, previous in (("__call__", call), ("__new__", new)):
                if previous is not _MISSING: restore(type.__setattr__, cls, name, previous)
                elif name in type.__getattribute__(cls, "__dict__"): restore(type.__delattr__, cls, name)
        _NATIVE["saved"].clear()
@_isolated
def _gc_enable():
    with _GC_LOCK:
        if not _GC_PAUSES: _GC_ENABLE()
def _is_class(value): return issubclass(type(value), type)  # Never read a base provider's __class__.
class _PendingClass:  # Overlapping builds share the first GC state, regardless of exit order.
    cell, owner, result = _MISSING, None, None
    def __init__(self, options=None, body=None):
        self.options, self.has_cell = options, type(body) is FunctionType and "__class__" in body.__code__.co_cellvars
    def __enter__(self):
        with _GC_LOCK:
            if not _GC_PAUSES: _NATIVE["gc"] = _GC_ISENABLED(), _GC_THRESHOLD()
            _GC_PAUSES.add(self)
            _GC_DISABLE(); _GC_SET_THRESHOLD(0)  # Even a captured gc.enable cannot restart automatic collection.
        return {"metaclass": self}
    def __exit__(self, *exc):
        with _GC_LOCK:
            _GC_PAUSES.remove(self); enabled, thresholds = _NATIVE["gc"]
            if not _GC_PAUSES: _GC_SET_THRESHOLD(*thresholds)
            (_GC_ENABLE if enabled and not _GC_PAUSES else _GC_DISABLE)()
    def __prepare__(self, name, bases):
        self.meta, attrs, self.options = prepare_class(name, bases, self.options)
        return attrs
    def __call__(self, name, bases, attrs):  # type fills the cell before descriptors or metaclass callbacks.
        if issubclass(type(attrs), dict) and dict.__contains__(attrs, "__classcell__"):
            self.cell = dict.__getitem__(attrs, "__classcell__")
        elif self.has_cell:
            with suppress(KeyError): self.cell = attrs["__classcell__"]
        if self.cell is _MISSING: attrs["__classcell__"] = self.cell = CellType(None)
        self.result = self.meta(name, bases, attrs, **self.options)
        if self.owner is not None and self.owner is not self.result: _reject_holdout()
        return self.result
    def matches(self, cls):  # Pin the first owner seen by a scan. A metaclass can reuse or change the cell.
        if self.result is not None: return self.result is cls
        if self.owner is None and type(self.cell) is CellType:
            with suppress(ValueError): self.owner = self.cell.cell_contents  # A compiler cell may still be empty.
        return self.owner is cls
@_isolated
def _guarded_build_class(function, name, /, *bases, **kwargs):
    base = _NATIVE["base"] if _AUDIT_STATE is not None and _NATIVE["depth"] else None
    pointer = base and any(_is_class(b) and issubclass(b, base) for b in bases)
    with _PendingClass(kwargs, function) if pointer else nullcontext(kwargs) as options:
        cls = _BUILD_CLASS(function, name, *bases, **options)
        if not base or not _is_class(cls): return cls
        if issubclass(cls, base): _guard_function_class(cls); _check_layouts()
        elif issubclass(cls, _NATIVE["layouts"][1]) or _holds_native_function(cls): _reject_holdout()
        return cls
def _holds_native_function(kind, seen=()):  # Include inherited fields, arrays and nested pointers.
    if not _is_class(kind) or kind in seen or not issubclass(kind, _NATIVE["data"]): return False
    if issubclass(kind, _NATIVE["base"]): return True
    fields = [field[1] for base in kind.__mro__ for field in base.__dict__.get("_fields_", ())]
    return any(_holds_native_function(inner, (*seen, kind)) for inner in (*fields, getattr(kind, "_type_", None)))
def _layout_fields(): return {cls: cls.__dict__.get("_fields_") for cls in _descendants(*_NATIVE["layouts"])}
def _check_layouts():  # Catch type() over real ctypes bases and late _fields_ assignments that bypass class hooks.
    _guard_function_classes(strict=True)
    for cls, fields in _layout_fields().items():
        if _NATIVE["fields"].get(cls, _MISSING) is not fields and (
                issubclass(cls, _NATIVE["layouts"][1]) or _holds_native_function(cls)): _reject_holdout()
def _collections(): return [stats["collections"] for stats in _GC_GET_STATS()]
def _gc_layout_check(phase, info):  # Check weakly held layouts before collection. Verify counts at both phases.
    wrong = _GC_CALLBACKS.count(_gc_layout_check) != 1 or _collections() != _NATIVE["checked"]
    if phase == "start" and not wrong:
        try:
            if _AUDIT_STATE is not None and _NATIVE["fields"] is not None: _check_layouts()
        except HoldoutGuardError: wrong = True
        _NATIVE["checked"][info["generation"]] += 1
    if wrong and _AUDIT_STATE is not None: _AUDIT_STATE["triggered"] = _AUDIT_STATE["deferred"] = True
def _check_scope_exit():
    _check_layouts()
    state, stub, slot = _AUDIT_STATE, _native_address(_NATIVE["stub"]), _NATIVE["base"].errcheck
    with _RENAME_LOCK:  # A pointer of the swap holds the stub still, with the refusing errcheck if it took one.
        for pointer, _, _, installed in _NATIVE["swapped"]:
            if _native_address(pointer) != stub: state["triggered"] = state["deferred"] = True
            if installed and slot.__get__(pointer) is not _blocked_native_errcheck:  # Removed with no call of the stub.
                if not state["triggered"]: state["deferred"] = True
                state["triggered"] = True
    if (state.get("deferred") or _GC_CALLBACKS.count(_gc_layout_check) != 1 or _collections() != _NATIVE["checked"]):
        _reject_holdout()
class _LayoutStandInType:  # A mixin for the metaclass: isinstance and issubclass answer for the real ctypes class.
    def __instancecheck__(cls, value):
        return isinstance(value, cls._real) if "_real" in cls.__dict__ else super().__instancecheck__(value)
    def __subclasscheck__(cls, subclass):
        if "_real" not in cls.__dict__: return super().__subclasscheck__(subclass)
        return issubclass(getattr(subclass, "_real", subclass), cls._real)  # A stand-in is the class it stands for.
def _layout_stand_ins(ctypes):  # Make type(...) run __init_subclass__ in ctypes and ctypes._endian.
    names = "Structure", "Union", "LittleEndianStructure", "BigEndianStructure", "LittleEndianUnion", "BigEndianUnion"
    made = {}  # One stand-in for each real class: on a little-endian host LittleEndianStructure is Structure.
    for real in (getattr(ctypes, name) for name in names):
        if real in made: continue
        refuse = issubclass(real, ctypes.Union)
        kind = type("StandInType", (_LayoutStandInType, type if refuse else type(real)), {})
        class Stand(*(() if refuse else (real,)), metaclass=kind):
            _real, _refuse = real, refuse
            def __init_subclass__(cls, **kwargs):
                if _AUDIT_STATE is not None and (cls._refuse or _holds_native_function(cls)): _reject_holdout()
                super().__init_subclass__(**kwargs)
        made[real] = Stand
    return {name: made[getattr(ctypes, name)] for name in names}
def _function_stand_in(ctypes):
    real = ctypes._CFuncPtr
    class Kind(_LayoutStandInType, type):
        def __new__(mcls, name, bases, members, **kwargs):
            if not bases: return type.__new__(mcls, name, bases, members)
            if _scope_active(): _reject_holdout()
            return type(real)(name, tuple(real if base is Stand else base for base in bases), members, **kwargs)
        __getattr__ = lambda cls, name: getattr(real, name)
    class Stand(metaclass=Kind):
        _real = real
        __new__ = lambda cls, *args, **kwargs: _reject_holdout() if _scope_active() else real(*args, **kwargs)
        __call__ = lambda self, *args, **kwargs: type(self).__call__(self, *args, **kwargs)  # The guarded one.
    return Stand
class _GuardedMemoryviewType(type):  # Code that tests isinstance(value, memoryview) keeps working.
    def __instancecheck__(cls, value): return isinstance(value, _MEMORYVIEW)
    def __subclasscheck__(cls, subclass): return issubclass(subclass, _MEMORYVIEW)
class _GuardedMemoryview(metaclass=_GuardedMemoryviewType):  # A ctypes view would allow unaudited pointer writes.
    @_isolated
    def __new__(cls, object):
        if _scope_active() and isinstance(object, _NATIVE["data"]): _reject_holdout()  # Not _AUDIT_STATE.
        return _MEMORYVIEW(object)
@contextmanager
def _native_guards():  # Enforce the ctypes allowlist at the call, which no audit event covers.
    if not _NATIVE["depth"] and _NATIVE["swapped"]:  # Finish interrupted writes before recording new originals.
        with _retry_restores() as restore: _restore_native_pointers(restore)
    try: ctypes = _ctypes_module()
    except ImportError: yield {}; return
    if _NATIVE["base"] is None:  # No pointer is allowed to run: prctl and renameat2 have handles held only here.
        library = ctypes.CDLL(None, use_errno=True)
        _NATIVE["call"], _NATIVE["layouts"] = ctypes._CFuncPtr.__call__, (ctypes.Structure, ctypes.Union)
        _NATIVE["data"] = ctypes._SimpleCData.__mro__[1]  # _ctypes._CData, the base of every ctypes object.
        lookup = lambda name: object.__getattribute__(library, "_FuncPtr")((name, library))  # Not the guarded lookups.
        prctl = _NATIVE["prctl"] = lookup("prctl")
        prctl.argtypes, prctl.restype = (ctypes.c_int, *[ctypes.c_ulong] * 4), ctypes.c_int
        _NATIVE["prctl_addr"] = _native_address(prctl)
        with suppress(AttributeError):  # Only a handle held here, never one that code in a scope can look up.
            rename = _NATIVE["rename"] = lookup("renameat2")
            rename.argtypes = ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint
            rename.restype = ctypes.c_int
            _NATIVE["rename_addr"] = _native_address(rename)  # Only an int: the handle itself is redirected in scopes.
        _NATIVE["stub"] = ctypes.CFUNCTYPE(ctypes.c_int)(_blocked_native_stub)
        _NATIVE.update(stand_ins=_layout_stand_ins(ctypes), buffers=_buffer_guards(ctypes), base=ctypes._CFuncPtr)
    with ExitStack() as stack:
        scrubbed = {k: 0 for k, v in vars(ctypes).items() if re.fullmatch(r"_\w+_addr", k) and type(v) is int}
        blocked = ("addressof", "CFUNCTYPE", "POINTER", "pointer", "byref", "py_object")
        scrubbed.update(dict.fromkeys(blocked, _blocked_call))
        handles = (_NATIVE["base"], ctypes.PyDLL)
        scrubbed.update({k: _Blocked() for k, v in vars(ctypes).items() if isinstance(v, handles)})
        aliases = {id(getattr(ctypes, k)): v for k, v in scrubbed.items() if callable(v)}
        if not _NATIVE["depth"]:  # CDLL builds its private _FuncPtr over the original base, under _guarded_build_class.
            init = ctypes.CDLL.__init__
            names = {k: v for k, v in vars(ctypes).items() if k in init.__code__.co_names}
            constructor = FunctionType(init.__code__, names, init.__name__, init.__defaults__)
            stack.enter_context(patch.object(ctypes.CDLL, "__init__", _isolated(constructor)))
        for module, names in [(builtins, {"__build_class__": _guarded_build_class, "memoryview": _GuardedMemoryview}),
                              (gc, dict(get_objects=_blocked_call, get_referrers=_blocked_call, enable=_gc_enable)),
                              (ctypes, scrubbed), (ctypes, _NATIVE["stand_ins"]),
                              (_IMPORT_MODULE("ctypes._endian"), _NATIVE["stand_ins"]), *_NATIVE["buffers"].items()]:
            stack.enter_context(patch.multiple(module, **names))
        if not _NATIVE["depth"]: _NATIVE["fields"] = _layout_fields()
        _NATIVE["depth"] += 1
        try:
            _guard_function_classes()
            if _NATIVE["depth"] == 1:
                with _PendingClass():  # Keep the count and callback installation together.
                    _NATIVE["checked"] = _collections()
                    _GC_CALLBACKS.append(_gc_layout_check)
                _swap_native_pointers()
            yield aliases
            if _AUDIT_STATE is not None: _check_scope_exit()  # A layout made with no later lookup: refused at the exit.
        finally:
            try:
                if _AUDIT_STATE is not None and not _AUDIT_STATE["triggered"]:
                    with suppress(HoldoutGuardError): _check_scope_exit()
            finally:
                _NATIVE["depth"] -= 1
                if not _NATIVE["depth"]: _restore_native_guards()
def _check_extension(name, origin=None, names=BLOCKED_MODULES):
    """Refuse a native module of the blocked set under any alias: by a part of its name or by its file."""
    parts = os.fsdecode(name).split(".")
    if origin is not None:
        file = os.path.basename(os.fsdecode(origin))
        if file.endswith(_EXTENSION_SUFFIXES): parts.append(file.partition(".")[0])
    if names.intersection(parts): _reject_holdout()
@_isolated
def _guarded_create_builtin(spec):  # No audit event for a fresh module with unwrapped functions.
    if _AUDIT_STATE is not None: _check_extension(spec.name, names=_BUILTIN_NAMES)
    return _CREATE_BUILTIN(spec)
@_isolated
def _guarded_spec_from_file_location(name, location=None, *args, **kwargs):
    if _AUDIT_STATE is not None and isinstance(location, (str, bytes, os.PathLike)): _check_extension(name, location)
    return _SPEC_FROM_FILE(name, location, *args, **kwargs)
def _guarded_extension_loader(create):
    def guarded(self, spec):
        if _AUDIT_STATE is not None: _check_extension(spec.name, self.path)
        return create(self, spec)
    return _isolated(guarded)
def _blocked_aliases(modules):
    """Map each blocked callable's identity to its replacement, including imports under another name."""
    return {id(value): _blocked_call for name, module in modules if name.partition(".")[0] in _REPLACED_MODULES
            and name != "posix" and module is not None for key, value in vars(module).items()
            if callable(value) and not key.startswith("__")
            and str(getattr(value, "__module__", "")).partition(".")[0] in _REPLACED_MODULES}
@contextmanager
def _preimported_guards():
    with ExitStack() as stack:
        modules = sys.modules.copy()
        aliases = _blocked_aliases(modules.items()) | stack.enter_context(_native_guards())
        for name, module in modules.items():
            if module is None or not hasattr(module, "__dict__"): continue
            blocked = name != "posix" and name.partition(".")[0] in _REPLACED_MODULES
            for key, value in list(vars(module).items()):
                if blocked and callable(value) and not key.startswith("__"): replacement = _blocked_call
                else: replacement = aliases.get(id(value), value)
                if replacement is not value: stack.enter_context(patch.object(module, key, replacement))
        if (ctypes := sys.modules.get("ctypes")) is not None and hasattr(ctypes, "CDLL"):
            stack.enter_context(patch.multiple(ctypes.CDLL, __getattribute__=_guarded_cdll_getattribute,
                                               __getitem__=_guarded_cdll_getitem))
        yield
def _build_scope_runtime():  # The open scopes and how often each was refused live only in this closure.
    active, counts, records = [], [], weakref.WeakKeyDictionary()  # Innermost last: what a global cannot reset.
    def refused(state, more=0):  # The count of an open scope (None: not open), raised by `more`: for good.
        for scope, cell in zip(active, counts):  # No id(): it is audited.
            if scope is state:
                cell[0] += more
                if more: records[state]["triggered"] = True
                return cell
    class State(MutableMapping):  # Not a dict: dict.__setitem__ cannot reach it.
        __slots__, __hash__, __eq__ = ("__weakref__",), object.__hash__, object.__eq__
        def __init__(self, **entries):  # A second call would empty the entries: counted, refused, nothing changed.
            if self in records: refused(self, 1); raise _HoldoutPermissionError(HOLDOUT_TRIGGER)
            records[self] = entries
        def __getitem__(self, key):  # What an open scope holds out of reach of any entry.
            cell = refused(self)
            if not cell or key not in ("triggered", "directories"): return records[self][key]
            return cell[0] > 0 if key == "triggered" else cell[1]
        def __setitem__(self, key, value):  # In an open scope the probe sets "triggered" or "deferred" to True: all
            if refused(self) is None: records[self][key] = value  # else is tampering, counted.
            else:
                fine = value is True and key in ("triggered", "deferred")
                refused(self, not fine or key == "triggered")
                if not fine: raise _HoldoutPermissionError(HOLDOUT_TRIGGER)
                records[self][key] = True
        def __delitem__(self, key):
            if refused(self) is None: return records[self].__delitem__(key)
            refused(self, 1)
            raise _HoldoutPermissionError(HOLDOUT_TRIGGER)
        __iter__, __len__ = lambda self: iter(records[self]), lambda self: len(records[self])
        def __ior__(self, other): return [self.update(other), self][1]
    stop_frame, internal, format_list = None, logging._is_internal_frame, traceback.format_list
    def ancestor():  # Skip holdout_scope and __enter__, or findCaller and audit to reach the stub.
        try: raise ZeroDivisionError
        except ZeroDivisionError as error: return error.__traceback__.tb_frame.f_back.f_back.f_back
    ancestor = FunctionType(ancestor.__code__, {})  # The tb_frame audit event exposes this helper's frame.
    def target(frame):  # A mutation callback can also have a probe adapter below the runner.
        return frame is not None and frame is not stop_frame and frame.f_globals is not globals()
    def findCaller(self, stack_info=False, stacklevel=1):
        frame, cur, info = ancestor(), None, None
        try:
            while stacklevel > 0 and target(frame.f_back):
                frame = frame.f_back
                if not internal(frame): stacklevel -= 1
            if stack_info:
                cur, stack = frame, []
                while target(cur):
                    code = cur.f_code
                    stack.append((code.co_filename, cur.f_lineno, code.co_name, None))
                    cur = cur.f_back
                info = "Stack (most recent call last):\n" + "".join(format_list(reversed(stack))).removesuffix("\n")
            return frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name, info
        finally: del cur, frame
    findCaller = FunctionType(findCaller.__code__, {}, argdefs=findCaller.__defaults__, closure=findCaller.__closure__)
    def audit(event, args):
        if active and _AUDIT_STATE is not active[-1]:  # Reset or replaced in a scope: refused at once, and at the exit.
            refused(active[-1], 1)
            raise _HoldoutPermissionError(HOLDOUT_TRIGGER)
        if event == "zpdk45.probe.call" and type(args[0]) is _CallKey:
            key, positional, keywords, result = args
            result.append(_IMPLEMENTATIONS[key](*positional, **keywords))
            return
        if _AUDIT_STATE is None: return
        if event == "ctypes.dlopen" and args and args[0] is not None: reject()  # Main program only.
        if event in ("sys._getframe", "sys.addaudithook", "ctypes.cdata"): reject()
        if event in ("ctypes.dlsym", "ctypes.dlsym/handle"):
            if _NATIVE["depth"] or len(args) < 2 or _ctypes_symbol(args[1]) not in CTYPES_SYMBOLS: reject()
            return  # In a scope never: prctl and renameat2 are the handles held here, not looked up again.
        if event == "import":
            _check_import(args[0])
            # _imp.create_dynamic reports the file of an extension module, which may be loaded under any alias name.
            if len(args) > 1 and isinstance(args[1], (str, bytes, os.PathLike)): _check_extension(args[0], args[1])
            return
        if event in PROCESS_LAUNCHES:
            try:
                if event == "subprocess.Popen": _check_popen_paths(*args)
            finally: reject()
        for path_index, fd_index in AUDIT_PATHS.get(event, ()):
            # An omitted dir_fd is reported as -1 by os.link and os.rename; "open" omits dir_fd entirely.
            dir_fd = _OPEN_DIR_FD.get() if event == "open" else None
            if dir_fd is _OPEN_DIR_FD_UNSET:
                # Only a copy of os.open that bypassed _guarded_open (mode is None) leaves the descriptor unknown.
                if len(args) < 2 or args[1] is None: reject()
                dir_fd = None
            if fd_index is not None and len(args) > fd_index and args[fd_index] != -1: dir_fd = args[fd_index]
            value = "." if args[path_index] is None else args[path_index]
            for name in (_sqlite_paths(value) if event == "sqlite3.connect" else (value,)):
                resolved = _check_audit_path(name, dir_fd=dir_fd)
        if event == "os.symlink": _check_audit_path(args[0], base=resolved.parent)  # Relative to the link, not dir_fd.
    def reject():
        state = active[-1] if active else _AUDIT_STATE  # The innermost scope, even if the module's state was replaced.
        if state is not None:
            state["triggered"] = True
            raise _HoldoutPermissionError(HOLDOUT_TRIGGER)
        raise HoldoutGuardError(HOLDOUT_TRIGGER)
    @contextmanager
    def holdout_scope(roots=None):
        global _AUDIT_STATE
        nonlocal stop_frame
        posix = sys.modules.get("posix")
        with suppress(ImportError): _ctypes_module()  # Loaded before the scope: its _ctypes import is refused inside.
        wrappers = dict(open=_guarded_open, stat=_guarded_stat, lstat=_guarded_lstat,
                        readlink=_guarded_readlink, access=_guarded_access)
        for names, guard in ((("listdir", "scandir", "chdir", "chmod", "chown", "utime"), _guarded_fd_operation),
                             (("mkfifo", "mknod"), _guarded_node)):
            wrappers.update({name: guard(getattr(os, name)) for name in names if hasattr(os, name)})
        wrappers = {name: _isolated(guard, name) for name, guard in wrappers.items()}  # Found by name.
        previous, register, caller, fn = _AUDIT_STATE, sys.addaudithook, nullcontext(), logging.Logger.findCaller
        if (getattr(fn, "__module__", None) == "logging" and getattr(fn, "__closure__", None) is None
                and getattr(getattr(fn, "__code__", None), "co_filename", None) == getattr(logging, "__file__", None)):
            caller = patch.object(logging.Logger, "findCaller", _isolated(findCaller))
        models = {(root / "models").resolve() for root in (ROOT, *(roots or ()))}
        opener = _isolated(_guarded_io_open, "open")
        state = State(triggered=False, directories=frozenset(models | {path / "fit" for path in models}))
        counts.append([0, state["directories"]])
        active.append(state)
        _AUDIT_STATE, sys.addaudithook = state, _blocked_call
        outer = stop_frame
        try:
            with (_preimported_guards(), _guarded_supports(wrappers), caller,
                  patch.object(sys, "meta_path", [_GuardedImports(), *sys.meta_path]),
                  patch.object(importlib, "import_module", _isolated(_guarded_import_module, "import_module")),
                  patch.object(_imp, "create_builtin", _guarded_create_builtin),
                  patch.object(importlib.util, "spec_from_file_location", _guarded_spec_from_file_location),
                  patch.object(importlib.machinery.ExtensionFileLoader, "create_module",
                               _guarded_extension_loader(importlib.machinery.ExtensionFileLoader.create_module)),
                  patch.multiple(builtins, __import__=_isolated(_guarded_import, "__import__"), open=opener),
                  patch.multiple(io, open=opener), patch.multiple(_io, open=opener), patch.multiple(os, **wrappers),
                  patch.multiple(posix, **wrappers) if posix is not None else nullcontext()):
                stop_frame = ancestor()
                if stop_frame is None or stop_frame.f_globals is not globals(): stop_frame = outer
                yield state
        finally:
            stop_frame = outer
            tampered, triggered = _AUDIT_STATE is not state, state["triggered"]  # Cleared or replaced, put back or not.
            del active[-1], counts[-1]
            _AUDIT_STATE, sys.addaudithook = previous, register
            records[state]["triggered"] = triggered or tampered
            if tampered: raise _HoldoutPermissionError(HOLDOUT_TRIGGER)
    if not getattr(sys.addaudithook, "_probe_blocked", False): sys.addaudithook(audit)
    return reject, lambda: bool(active), holdout_scope
_reject_holdout, _scope_active, _holdout_scope = _build_scope_runtime()
del _build_scope_runtime
class _GuardedImports:
    @_isolated
    def find_spec(self, fullname, path=None, target=None): return _check_import(fullname)
def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    # Cached builtins skip both the import audit event and meta_path.
    if _AUDIT_STATE is not None and not level and name.partition(".")[0] in BLOCKED_MODULES: _reject_holdout()
    return _IMPORT(name, globals, locals, fromlist, level)
def _guarded_import_module(name, package=None):
    if _AUDIT_STATE is not None: _check_import(importlib.util.resolve_name(name, package))  # The full request.
    return _IMPORT_MODULE(name, package)
@contextmanager
def _guarded_supports(wrappers):
    """Swap the native functions that os.supports_dir_fd and its siblings keep for the guarded ones."""
    sets = [value for name, value in vars(os).items() if name.startswith("supports_") and isinstance(value, set)]
    saved = [(members, set(members)) for members in sets]
    current = {getattr(os, name, None): guard for name, guard in wrappers.items()}  # Natives, or an outer scope's.
    try:
        for members, original in saved:
            for function in original:
                guard = current.get(function)
                if guard is None and getattr(function, "__module__", None) == "posix":
                    guard = wrappers.get(getattr(function, "__name__", None))
                if guard is not None:
                    members.discard(function)
                    members.add(guard)
        yield
    finally:
        for members, original in saved:
            members.clear()
            members.update(original)
@dataclass
class ProbeSpec:
    nominal_fn: object
    status2_mutants: Mapping
    status1_mutants: Mapping
    verify_fn: object
    fixture_paths: tuple = ()
    json_loader: object = None
@dataclass
class Case:
    target: str
    name: str
    expected: int
    run: object
    mutants: tuple = ()
    deadline: float | None = None
def _status(result):
    imported_core = sys.modules.get("checks.contract_core")
    target_result = getattr(imported_core, "ContractResult", core.ContractResult)
    if isinstance(result, (core.ContractResult, target_result)): result = result.status
    if not core.is_strict_int(result) or result not in (0, 1, 2):
        raise ValueError("verifier must return an integer status in 0, 1, 2")
    return result
def _plan_target(root, name):
    module, separator, symbol = name.partition(":")
    names = module.split(".")
    if (separator and not symbol.isidentifier()) or not module:
        raise ValueError("target must be MODULE[:SYMBOL] or a Python file")
    if module.endswith(".py") or "/" in module or "\\" in module:
        candidates = [assert_no_holdout_access(module, root=root)]
        module = None
    else:
        if not all(part.isidentifier() for part in names): raise ValueError("invalid dotted target module name")
        base = root.joinpath(*names)
        candidates = [assert_no_holdout_access(base.with_suffix(".py"), root=root),
                      assert_no_holdout_access(base / "__init__.py", root=root)]
        for end in range(1, len(names)):
            package = assert_no_holdout_access(root.joinpath(*names[:end], "__init__.py"), root=root)
            if not package.is_relative_to(root): raise ValueError("target package must resolve within --root")
    for candidate in candidates:
        if not candidate.is_relative_to(root): raise ValueError("target source must resolve within --root")
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None: raise FileNotFoundError("target source does not exist")
    return path, module, symbol or "probe_spec"
def _fixture_path(value, root, *, traversed=None):
    value = os.fsdecode(value)
    assert_no_holdout_access(value, root=root)
    parts = (root / value).relative_to(root).parts
    path = root
    for part in parts:
        if part == "..":
            if path == root: raise ValueError("fixture traversal escapes --root")
            if not path.is_dir(): raise ValueError("fixture traversal requires an existing directory before '..'")
            if traversed is not None: traversed.append(path.relative_to(root))
            path = path.parent
            continue
        path /= part
        _check_name(path)
        if path.is_symlink(): raise ValueError("fixture traversal through a symlink")
    return path

def _materialize_fixtures(fixtures, root, view):
    paths, directories = [], set()
    for fixture in fixtures:
        path = Path(os.fsdecode(fixture))
        original = path.relative_to(view) if path.is_relative_to(view) else path
        traversed = []
        source = _fixture_path(original, root, traversed=traversed)
        paths.append((source, _fixture_path(source.relative_to(root), view)))
        directories.update(_fixture_path(directory, view) for directory in traversed)
    # Opening the supplied spelling also needs directories canceled by '..'.
    for directory in sorted(directories): directory.mkdir(parents=True, exist_ok=True)
    for source, target in paths: _copy_selected_file(source, target)

def _load_spec(root, view, plan):
    path, module, symbol = plan
    path = view / path.relative_to(root)
    if module:
        loaded = importlib.import_module(module)
        if assert_no_holdout_access(loaded.__file__, root=view) != path:
            raise ValueError("target import resolved to a different source")
    else:
        module = "_contract_probe_" + sha256(os.fsencode(path)).hexdigest()
        description = importlib.util.spec_from_file_location(module, path)
        loaded = importlib.util.module_from_spec(description)
        sys.modules[module] = loaded
        description.loader.exec_module(loaded)
    factory = getattr(loaded, symbol)
    _materialize_fixtures(getattr(factory, "fixture_paths", ()), root, view)
    spec = factory()
    # A script entry point and an imported copy can define the same spec class.
    spec = ProbeSpec(spec.nominal_fn, spec.status2_mutants, spec.status1_mutants, spec.verify_fn,
                     getattr(spec, "fixture_paths", ()), getattr(spec, "json_loader", None))
    _materialize_fixtures(spec.fixture_paths, root, view)
    if spec.json_loader is None: spec.json_loader = getattr(loaded, "load_json_bounded", None)
    return spec
def _mutants(mapping):
    items = tuple(mapping.items()) if isinstance(mapping, Mapping) else tuple(mapping)
    names = set()
    for name, mutate in items:
        if not isinstance(name, str) or not name or name in names or not callable(mutate):
            raise ValueError("mutants must have unique nonempty names and callable mutations")
        names.add(name)
    return items
def _mutation_case(target, verify, fixture, mutations=(), *, expected=0):
    names = tuple(name for name, _ in mutations)
    def run():
        local = deepcopy(fixture)
        for _, mutate in mutations:
            replacement = mutate(local)
            if replacement is not None: local = replacement
        return verify(local)
    return Case(target, " + ".join(names) or "nominal", expected, run, names)
def _target_cases(target, spec, max_pairs):
    evidence, semantic = _mutants(spec.status2_mutants), _mutants(spec.status1_mutants)
    fixture = spec.nominal_fn()
    yield _mutation_case(target, spec.verify_fn, fixture)
    for expected, mutants in ((1, semantic), (2, evidence)):
        for mutant in mutants: yield _mutation_case(target, spec.verify_fn, fixture, (mutant,), expected=expected)
    for pair in islice(product(evidence, semantic), max_pairs):
        yield _mutation_case(target, spec.verify_fn, fixture, pair, expected=2)

HOSTILE_STRING = b'"' + b'\\"' * 34_003 + b"x"
JSON_MUTANTS = (
    ("unterminated-escaped-string", HOSTILE_STRING),
    ("oversize-json", b" " * core.MAX_JSON_BYTES + b"0"),
    ("depth-65", b"[" * 65 + b"0" + b"]" * 65),
    ("depth-12000", b"[" * 12_000 + b"0" + b"]" * 12_000),
    ("duplicate-key", b'{"a":1,"a":2}'),
    ("nested-duplicate-key", b'{"b":[{"a":1,"\\u0061":2}]}'),
    ("nan", b"NaN"),
    ("positive-infinity", b"Infinity"),
    ("negative-infinity", b"-Infinity"),
    ("integer-4401-digits", b"1" + b"0" * 4400),
    ("bool-true", b'{"integer":true}'),
    ("bool-false", b'{"integer":false}'),
    ("invalid-utf8", b'\xff\xfe'),
    ("nul-in-json", b'"\0"'),
    ("corrupted-input", object.__new__(object)),
)
def _json_cases(name, loader, contract=core):
    def verify(raw, integer):
        def check():
            value = loader(raw)
            if integer and not contract.is_strict_int(value["integer"]):
                raise contract.EvidenceError("integer field has the wrong type")
        return contract.run_two_stage([check], []).status
    yield Case(name, "nominal-json", 0, lambda: verify(b'{"integer":0}', True))
    for mutation, raw in JSON_MUTANTS:
        def run(raw=raw, integer=mutation.startswith("bool-")): return verify(raw, integer)
        deadline = 0.25 if mutation == "unterminated-escaped-string" else None
        yield Case(name, mutation, 2, run, (mutation,), deadline)
def _boundary_cases():
    low, high = "0.125", "0.875"
    values = (("lower-bound", low, True), ("upper-bound", high, True),
        ("lower-minus-1e-9", "0.124999999", False), ("upper-plus-1e-9", "0.875000001", False))
    for name, value, accepted in values:
        yield Case("core:numeric", name, int(not accepted),
                   lambda value=value: int(not core.in_inclusive_bounds(value, low, high)), (name,))

_FIRST = "a" * 64
_SECOND = "b" * 64
_ANCHORS = {"kit_sha256": _FIRST, "tool_lock_sha256": _SECOND, "input_sha256": _FIRST}
_REPORT = json.dumps({**_ANCHORS, "result": "original"}).encode()
_DONOR = json.dumps({**_ANCHORS, "result": "donor"}).encode()
_RELOCATED = "other/renamed.lib"

def _core_verify(fixture):
    registry = core.NamespaceRegistry()
    views = core.ContentIdentityIndex()
    ownership = None
    def releases():
        nonlocal ownership
        ownership = core.ReleaseOwnershipGuard(
            fixture["current"], fixture["earlier"], owned_dirs=("libs",), legacy_allowlist=fixture["allowlist"])
    def physical():
        if fixture["physical_fault"]: raise core.SemanticError("physical fault")
    return core.run_two_stage((lambda: [registry.register("rail", name) for name in fixture["rails"]],
            lambda: registry.register("pin", "0", role=fixture["ground_role"]), lambda: core.validate_cdl_calls(
                ("IO_DOWN",), (fixture["call"],)), lambda: [views.register(*entry) for entry in fixture["views"]],
            releases, lambda: core.verify_pinned_report(fixture["report"], sha256(_REPORT).hexdigest(), _ANCHORS)),
        (lambda: ownership.check(), physical))

def _set_field(field, value):
    def mutate(fixture): fixture[field] = deepcopy(value)
    return mutate
def core_probe_spec():
    """Return the built-in fixture and its isolated evidence and semantic faults."""
    def nominal():
        return dict(rails=("VDDA", "VDDA"), ground_role="ground", call="IO_DOWN", report=_REPORT,
                    views=(("gds", "views/io.gds", _FIRST), ("sym", "views/io.sym", _SECOND)),
                    current={"libs/a": _FIRST}, earlier={}, allowlist=(), physical_fault=False)
    return ProbeSpec(nominal, {"rail-case-collision": _set_field("rails", ("VDDA", "vdda")),
            "cdl-case-mismatch": _set_field("call", "io_down"),
            "spice-ground-as-signal": _set_field("ground_role", "signal"), "cross-format-alias": _set_field(
                "views", (("gds", "views/io.gds", _FIRST), ("sym", "views/io.sym", _FIRST))),
            "ancestor-path-collision": _set_field("current", {"libs/a": _FIRST, "libs/a/b": _SECOND}),
            "donor-report-swap": _set_field("report", _DONOR)}, {"physical-fault": _set_field("physical_fault",
                True), "relocated-owned-copy": _set_field("earlier", {_RELOCATED: _FIRST})}, _core_verify)
self_probe_spec = core_probe_spec
def _identity_cases():
    spec = core_probe_spec()
    fixture = spec.nominal_fn()
    yield _mutation_case("core:identity", spec.verify_fn, fixture)
    physical = ("physical-fault", spec.status1_mutants["physical-fault"])
    relocated = ("relocated-owned-copy", spec.status1_mutants["relocated-owned-copy"])
    for mutant in (*spec.status2_mutants.items(), relocated):
        expected = 1 if mutant is relocated else 2
        yield _mutation_case("core:identity", spec.verify_fn, fixture, (mutant,), expected=expected)
        yield _mutation_case("core:identity", spec.verify_fn, fixture, (mutant, physical), expected=expected)
    allowlist = ("exact-legacy-allowlist", _set_field("allowlist", ((_RELOCATED, _FIRST),)))
    yield _mutation_case("core:identity", spec.verify_fn, fixture, (relocated, allowlist))

_CASES, _CASE_IMPORTS = (), nullcontext
class _CaseDeadline(BaseException): pass
def _expire_case(_signal, _frame): raise _CaseDeadline()
@contextmanager
def _case_deadline(seconds):
    if seconds is None:
        yield
        return
    previous = signal.signal(signal.SIGALRM, _expire_case)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try: yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
def _run_case(index):
    case = _CASES[index]
    actual, error, timed_out = None, None, False
    with _CASE_IMPORTS() as roots, _holdout_scope(roots) as guard:
        start = time.monotonic()
        try:
            with _case_deadline(case.deadline): actual = _status(case.run())
        except _CaseDeadline: timed_out = True
        except HoldoutGuardError: pass
        except BaseException as exc:
            # A callback can raise outside Exception (e.g. GeneratorExit): keep the case identity, not the pool's.
            error = type(exc).__name__
        if case.deadline is not None: timed_out |= time.monotonic() - start >= case.deadline  # Before any teardown.
        if guard["triggered"]: return "holdout", None
    if actual == case.expected and error is None and not timed_out: return "pass", None
    result = dict(target=case.target, name=case.name, expected=case.expected, actual=actual, mutants=case.mutants)
    if error is not None: result["error"] = error
    if timed_out: result["error"] = "elapsed time exceeded case budget"
    pair = case.expected == 2 and len(case.mutants) == 2
    return ("crash" if error is not None and not pair else "survived"), result

def _ignore_rules(root):
    path = assert_no_holdout_access(".gitignore", root=root)
    if not path.is_file(): return ()
    # The source tree uses root ignore rules: directory rules cover descendants, later rules override earlier ones.
    return tuple(line for line in path.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#"))
def _ignored(path, rules, *, directory):
    ignored = False
    for rule in rules:
        negate = rule.startswith("!")
        pattern = rule.removeprefix("!")
        anchored = pattern.startswith("/")
        directory_only = pattern.endswith("/")
        pattern = pattern.strip("/")
        for index, part in enumerate(path.parts):
            if directory_only and index == len(path.parts) - 1 and not directory: continue
            if anchored or "/" in pattern: candidate = "/".join(path.parts[:index + 1])
            else: candidate = part
            if fnmatchcase(candidate, pattern): ignored = not negate
    return ignored
def _copy_selected_file(source, target):
    if not target.exists() and source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

def _copy_source_tree(root, view, included):
    """Materialize permitted inputs so even direct metadata lookups see the filtered tree."""
    rules = _ignore_rules(root)
    findings = []
    def ignore(directory, names):
        folder = Path(directory)
        excluded = []
        for name in names:
            source = folder / name
            # copytree lists entry names before this filter: check the name before file type, targets or contents.
            if _forbidden(source) or source == view.parent or (folder == root and name == ".git"):
                excluded.append(name)
                continue
            target = source
            if source.is_symlink():
                try: target = assert_no_holdout_access(source, root=root)
                except HoldoutGuardError:
                    excluded.append(name)
                    continue
                link = Path(os.readlink(source))
                if (link.is_absolute() or not target.is_relative_to(root)
                        or not Path(os.path.abspath(folder / link)).is_relative_to(root)):
                    findings.append(f"{source.relative_to(root)}: symlink escapes the hygiene view")
                    excluded.append(name)
                    continue
            if folder == root and (name.startswith(".") or (
                name in _LOCAL_HYGIENE_DIRS and _ignored(Path(name), rules, directory=True))) and target.is_dir():
                excluded.append(name)
        return excluded
    shutil.copytree(root, view, symlinks=True, ignore=ignore)
    for path in included: _copy_selected_file(path, view / path.relative_to(root))
    return findings

@contextmanager
def _source_view(root, included):
    """Provide a temporary source tree containing the permitted inputs."""
    root = Path(root).absolute()
    with TemporaryDirectory(prefix="zpdk45-source-") as scratch:
        view = Path(scratch).resolve() / "source"
        findings = _copy_source_tree(root, view, included)
        yield view, findings
def hygiene_scope(root, changed=()): return _source_view(root, changed)

def _local_modules(*roots):
    modules = {}
    for name, module in sys.modules.copy().items():
        if module is None or (name == "__main__" and vars(module) is not globals()): continue  # Not the probe itself.
        source = getattr(module, "__file__", None)
        locations = (source,) if source else getattr(module, "__path__", ())
        if any(Path(location).is_relative_to(root) for location in locations for root in roots): modules[name] = module
    return modules

@contextmanager
def _target_scope(root, inputs, fixtures):
    with _source_view(root, inputs) as (view, _):
        if root != ROOT:
            # Minimal target trees can use the probe helpers: load them from the view so project roots agree.
            for name in ("checks/common.py", "checks/contract_core.py", "env/python_requirement.py",
                         "tools/adversarial_probe.py"):
                _copy_selected_file(ROOT / name, _fixture_path(name, view))
        _materialize_fixtures(fixtures, root, view)
        target_modules = {}
        @contextmanager
        def imports():
            # Keep the runner's modules installed between callbacks so the pool can resolve the callable.
            previous = _local_modules(ROOT, root, view)
            for name in previous: del sys.modules[name]
            sys.modules.update(target_modules)
            try: yield root, view
            finally:
                target_modules.clear()
                target_modules.update(_local_modules(view))
                for name in target_modules: del sys.modules[name]
                sys.modules.update(previous)
        search_path = [entry for entry in sys.path if not (
            Path(entry).absolute().is_relative_to(root) or Path(entry).absolute().is_relative_to(ROOT))]
        with chdir(view), patch.object(sys, "path", [str(view), *search_path]): yield view, imports

@contextmanager
def _hygiene_guard(root):
    """Apply the Rule 5 guard and licence exclusions inside the copied tree."""
    real_loads = tomllib.loads
    reuse_path = assert_no_holdout_access("REUSE.toml", root=root)
    reuse = reuse_path.read_text(encoding="utf-8") if reuse_path.is_file() else None
    def loads(text, *args, **kwargs):
        document = real_loads(text, *args, **kwargs)
        if text == reuse:
            # SPDX annotations for excluded inputs must not glob under those inputs or be unmatched in this view.
            annotations = []
            for entry in document["annotations"]:
                paths = entry["path"]
                if isinstance(paths, str): paths = (paths,)
                paths = [pattern for pattern in paths if not _forbidden(pattern)]
                if paths: annotations.append({**entry, "path": paths})
            document["annotations"] = annotations
        return document
    with _holdout_scope() as guard, patch.object(tomllib, "loads", loads):
        try: yield guard
        finally:
            if guard["triggered"]: raise HoldoutGuardError(HOLDOUT_TRIGGER)

def _style_findings(path, relative, licence):
    contents = path.read_text(encoding="utf-8")
    findings = []
    lines = contents.splitlines()
    for number, line in enumerate(lines, 1):
        if len(line) > 120: findings.append(f"{relative}:{number}: exceeds 120 columns")
        if line != line.rstrip(): findings.append(f"{relative}:{number}: trailing whitespace")
    try: holders, expressions = licence.file_statements(relative, contents)
    except ValueError as error: findings.append(str(error))
    else:
        tags = (licence.COPYRIGHT_TAG, licence.LICENCE_TAG)
        if licence.comment_delimiters(relative)[0] and not (holders and expressions):
            findings.append(f"{relative}: missing SPDX header")
        for number, line in enumerate(lines[4:licence.HEADER_LINES], 5):
            if any(tag + ":" in line for tag in tags):
                findings.append(f"{relative}:{number}: SPDX header must be within the first four lines")
    return findings

class _HygieneResult(unittest.TestResult):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard
    def addError(self, test, error):
        super().addError(test, error)
        if self.guard["triggered"]: self.stop()

def _run_hygiene(root, changed, report, *, checkout):
    findings, checks, skipped = [], {}, []
    report.update(checked=True, passed=False, findings=findings, suites=checks, skipped=skipped)
    with _hygiene_guard(root) as guard:
        rules = _ignore_rules(root)
        privacy = importlib.import_module("tests.test_tree_privacy")
        licence = importlib.import_module("tests.test_licence_headers")
        for path in changed:
            relative = path.relative_to(root)
            if not path.is_file():
                findings.append(f"{relative}: changed file missing or not regular")
                continue
            try: findings.extend(_style_findings(path, relative, licence))
            except UnicodeDecodeError: findings.append(f"{relative}: changed file is not UTF-8 text")
        for directory, names, files in os.walk(root):
            folder = Path(directory)
            if folder == root:
                names[:] = [name for name in names if not name.startswith(".") and not (
                    name in licence.LOCAL_DIRS and _ignored(Path(name), rules, directory=True))]
            for name in files:
                path = folder / name
                relative = path.relative_to(root)
                if "review" in relative.parts[:-1] and path.suffix.casefold() == ".md":
                    try: licence.file_statements(relative, path.read_text(encoding="utf-8"))
                    except (ValueError, UnicodeError) as error: findings.append(str(error))
                    else: findings.append(f"{relative}: stray review document")
                elif (path.suffix in {".pyc", ".pyo", ".log", ".tmp", ".swp", ".rej", ".orig", ".rejected"}
                      or name == "core" or name.endswith("~")) and not _ignored(relative, rules, directory=False):
                    findings.append(f"{relative}: unignored local artifact")
        names = [privacy.__name__, licence.__name__]
        if (root / _VOCABULARY_PATH).is_file(): names.append(_VOCABULARY_SUITE)
        elif checkout:
            checks[_VOCABULARY_SUITE] = {"tests": 0, "passed": False}
            findings.append(f"{_VOCABULARY_PATH}: missing required vocabulary suite")
        else: checks[_VOCABULARY_SUITE] = {"status": "skipped_exported"}
        for name in names:
            source = assert_no_holdout_access(name.replace(".", "/") + ".py", root=root)
            if not source.is_file():
                # A minimal fixture tree may carry no test code of its own.
                if name == privacy.__name__:
                    problems, _ = privacy.privacy_scan(root)
                    findings.extend(problems)
                elif name == licence.__name__ and (root / "REUSE.toml").is_file():
                    try: licence.validate(root)
                    except ValueError as error: findings.append(str(error))
                continue
            suite = unittest.defaultTestLoader.loadTestsFromName(name)
            if name == _VOCABULARY_SUITE:
                def flatten(tests):  # The full runner imports a BytesIO subclass.
                    for test in tests:
                        if isinstance(test, unittest.TestSuite): yield from flatten(test)
                        else: yield test
                selected = []
                for test in flatten(suite):
                    if test.id() == _VOCABULARY_EXCLUDED:
                        skipped.append({
                            "test": test.id(), "reason": "Imports an excluded fit-tree geometry helper. "
                                      "Covered by make check-fast outside this probe."})
                    else: selected.append(test)
                suite = unittest.TestSuite(selected)
            result = _HygieneResult(guard)
            suite.run(result)
            checks[name] = {"tests": result.testsRun, "passed": result.wasSuccessful() and not result.skipped}
            for test, trace in result.failures + result.errors:
                findings.append(f"{test.id()}: {trace.strip().splitlines()[-1]}")
            for test, reason in result.skipped:
                findings.append(f"{test.id()}: required hygiene test skipped ({reason})")
            for test in result.unexpectedSuccesses:
                findings.append(f"{test.id()}: expected failure unexpectedly passed")
    report.update(passed=not findings and all(suite.get("passed", True) for suite in checks.values()),
                  findings=sorted(set(findings)))

def _hygiene_child(arguments, *, checkout):
    root = Path.cwd()
    if (root / "tests/__init__.py").is_file():
        # A full checkout supplies its own suites and imports; only minimal fixture trees need the bootstrap helpers.
        sys.path[:] = [entry for entry in sys.path if entry != str(ROOT)]
    sys.path.insert(0, str(root))
    report = {}
    try:
        changed = tuple(assert_no_holdout_access(path, root=root) for path in arguments)
        with redirect_stdout(sys.stderr): _run_hygiene(root, changed, report, checkout=checkout)
    except HoldoutGuardError:
        print(json.dumps({"status": HOLDOUT_TRIGGER, "hygiene": report}))
        return 2
    print(json.dumps(report))
    return 0

def _hygiene(root, changed, report):
    bootstrap = ("import sys; sys.path.insert(0, sys.argv[1]); "
        "from tools.adversarial_probe import _hygiene_child; "
        "raise SystemExit(_hygiene_child(sys.argv[3:], checkout=sys.argv[2] == 'checkout'))")
    # Check for the directory entry before filtering: a pruned symlink in its place must report an incomplete checkout.
    kind = "checkout" if os.path.lexists(root / _VOCABULARY_PATH.parents[1]) else "export"
    with hygiene_scope(root, changed) as (view, findings):
        relative = [str(path.relative_to(root)) for path in changed]
        result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap, str(ROOT), kind, *relative],
                                cwd=view, stdout=subprocess.PIPE, text=True)
    if result.returncode == 2 and result.stdout:
        refusal = json.loads(result.stdout)
        if refusal.get("status") == HOLDOUT_TRIGGER:
            report.update(refusal["hygiene"])
            _reject_holdout()
    result.check_returncode()
    report.update(json.loads(result.stdout))
    if findings:
        report["findings"] = sorted(set(report["findings"] + findings))
        report["passed"] = False

def _run_cases(cases, jobs, report, imports):
    global _CASES, _CASE_IMPORTS
    _CASES, _CASE_IMPORTS = tuple(cases), imports
    status = 0
    try:
        with ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context("fork")) as pool:
            for case, (outcome, reproducer) in zip(_CASES, pool.map(_run_case, range(len(_CASES)))):
                if outcome == "holdout": raise HoldoutGuardError(HOLDOUT_TRIGGER)
                if case.mutants:
                    report["mutations_run"] += 1
                    report["killed" if outcome == "pass" else "survived"] += 1
                if reproducer is not None:
                    report["reproducers"].append(reproducer)
                    status = max(status, 2 if outcome == "crash" else 1)
    finally: _CASES, _CASE_IMPORTS = (), nullcontext
    return status

def _write_report(path, report):
    data = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if path is None: return print(data, end="")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None: temporary.unlink(missing_ok=True)

def _output_from_invalid_args(argv):
    output_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    output_parser.add_argument("--out", type=Path)
    try: args, _ = output_parser.parse_known_args(argv)
    except argparse.ArgumentError: return None
    return args.out

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument("--targets", nargs="+", default=())
    parser.add_argument("--fixture", nargs="+", action="extend", default=[],
                        help="declare input paths for the holdout guard")
    parser.add_argument("--max-pairs", type=int, default=120)
    parser.add_argument("--changed-files", nargs="+", default=())
    parser.add_argument("--check-hygiene", action="store_true")
    argv = list(sys.argv[1:] if argv is None else argv)
    start = time.monotonic()
    report = dict(schema_version=1, mutations_run=0, killed=0, survived=0, reproducers=[],
                  hygiene={"checked": False}, holdout_guard={"status": "clean", "triggered": False})
    out, exit_status, cwd = None, 2, Path.cwd()
    original_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        try: args = parser.parse_args(argv)
        except SystemExit as error:
            if error.code != 2: return error.code
            requested_out = _output_from_invalid_args(argv)
            if requested_out is not None: out = assert_no_holdout_access(requested_out, root=cwd)
            raise argparse.ArgumentError(None, "invalid command line") from error
        if args.out is not None: out = assert_no_holdout_access(args.out, root=cwd)
        for value in (args.root, *args.targets, *args.fixture, *args.changed_files): assert_no_holdout_access(value)
        root = assert_no_holdout_access(args.root, root=cwd)
        for name in args.fixture: _fixture_path(name, root)
        changed = tuple(assert_no_holdout_access(name, root=root) for name in args.changed_files)
        if any(not path.is_relative_to(root) for path in changed):
            raise ValueError("changed files must resolve within --root")
        if not root.is_dir() or not 1 <= args.jobs <= 64 or not 0 <= args.max_pairs <= sys.maxsize:
            raise ValueError("invalid root, job count, or pair limit")
        plans = [_plan_target(root, name) for name in args.targets]
        cases = [*_json_cases("core:json", core.load_json_bounded), *_boundary_cases(), *_identity_cases()]
        jobs = min(args.jobs, job_budget()) if "ZPDK45_JOBS" in os.environ else args.jobs
        scope = nullcontext((root, nullcontext))
        if plans: scope = _target_scope(root, [plan[0] for plan in plans], args.fixture)
        with scope as (view, imports):
            with imports() as roots, _holdout_scope(roots) as guard:
                try:
                    if plans:
                        specs = [_load_spec(root, view, plan) for plan in plans]
                        for name, spec in zip(args.targets, specs):
                            cases.extend(_target_cases(name, spec, args.max_pairs))
                            if spec.json_loader is not None:
                                contract = importlib.import_module("checks.contract_core")
                                cases.extend(_json_cases(name + ":json", spec.json_loader, contract))
                    else: cases.extend(_target_cases("core", core_probe_spec(), args.max_pairs))
                finally:
                    if guard["triggered"]: raise HoldoutGuardError(HOLDOUT_TRIGGER)
            exit_status = _run_cases(cases, min(jobs, len(cases)), report, imports)
        if args.check_hygiene:
            _hygiene(root, changed, report["hygiene"])
            if not report["hygiene"]["passed"]: exit_status = max(exit_status, 1)
    except HoldoutGuardError:
        report["holdout_guard"] = {"status": HOLDOUT_TRIGGER, "triggered": True}
        exit_status = 2
    except KeyboardInterrupt: raise
    except BaseException as error:
        report["error"] = type(error).__name__
        exit_status = 2
    finally: sys.dont_write_bytecode = original_bytecode
    report["wall_seconds"] = round(time.monotonic() - start, 6)
    try: _write_report(out, report)
    except OSError as error:
        print(f"could not write probe report ({type(error).__name__})", file=sys.stderr)
        return 2
    return exit_status

if __name__ == "__main__": raise SystemExit(main())
