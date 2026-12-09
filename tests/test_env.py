# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Environment checks and deliberate failures; no EDA tools or pip imports."""

import copy
from contextlib import redirect_stdout
from functools import cache
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from tests.hvt_fit_fixture import (
    FixtureHang, REAP_SECONDS, assert_detached_tree_reaped, assert_guarded_command, assert_reaped,
    detached_sleeping_tree, guarded_run,
)
from tests.test_kit_release import SharedKitFixture

# The bootstrap, install, image and version commands took up to 1.099 s.
COMMAND_SECONDS = 4

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / "env"
sys.path.insert(0, str(ENV))
import check_tools
import archive_image
import install_tools
import image as image_builder
import lock
import digital_tools


def write_json(path, value):
    path.write_text(json.dumps(value))


def executable(path, body):
    path.write_text("#!" + sys.executable + "\n" + body)
    path.chmod(0o755)


def private_text(text):
    patterns = [r"/" + r"home/[^\s\"']+", r"/" + r"Users/[^\s\"']+",
                r"https:" + r"//[^\s]*/issues/\d+"]
    return any(re.search(pattern, text) for pattern in patterns)


def read_text_file(path):
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\x00" in text else text


def oci_archive(path, corrupt=False, media="application/vnd.oci.image.manifest.v1+json",
                layer_bytes=b"project test layer"):
    """A tiny real OCI graph, with a pinned manifest and one or more layers."""
    blobs = {}

    def blob(content, media):
        encoded = content if isinstance(content, bytes) else json.dumps(content).encode()
        identity = hashlib.sha256(encoded).hexdigest()
        blobs["blobs/sha256/" + identity] = encoded
        return {"digest": "sha256:" + identity, "size": len(encoded), "mediaType": media}

    config = blob(b'{}', "application/vnd.oci.image.config.v1+json")
    payloads = layer_bytes if isinstance(layer_bytes, (list, tuple)) else [layer_bytes]
    layers = [blob(payload, "application/vnd.oci.image.layer.v1.tar") for payload in payloads]
    manifest = blob(dict(schemaVersion=2, mediaType=media, config=config, layers=layers), media)
    if corrupt:
        blobs["blobs/sha256/" + layers[0]["digest"].split(":")[1]] = b"wrong layer bytes"
    contents = {"index.json": json.dumps(dict(schemaVersion=2, manifests=[manifest])).encode(),
                "oci-layout": b'{"imageLayoutVersion":"1.0.0"}', **blobs}
    with tarfile.open(path, "w") as archive:
        for name, content in contents.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return manifest["digest"].split(":")[1]


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        selection = mock.patch.dict(os.environ, TOOLS_DIGITAL="required")
        selection.start()
        self.addCleanup(selection.stop)
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="env-test-", dir=build)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = json.loads(lock.DEFAULT_LOCK.read_text())
        self.wheel_data = json.loads(lock.LIBRELANE_LOCK.read_text())

    def invoke(self, command, **kwargs):
        environment = dict(kwargs.pop("env", os.environ))
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        operation = f"bootstrap {Path(command[0]).name} {Path(command[1]).name}"
        return guarded_run([str(arg) for arg in command], text=True, operation=operation,
                           capture_output=True, timeout=COMMAND_SECONDS, env=environment, **kwargs)


class FixtureCommandTests(WorkspaceTest):
    def test_recipe_commands_stop_their_children_on_a_hang(self):
        from tests import test_corner_library_comparison_guide as corner
        from tests import test_counter_timing_block as counter
        from tests import test_librelane_counter_jobs_guide as jobs
        from tests import test_librelane_drc_view_guide as markers
        from tests import test_pex_inverter_recipe as inverter
        from tests import test_techlef_command_guide as techlef

        cases = (
            (corner, corner.CornerLibraryComparisonGuideTests, 2, 'corner library comparison recipe',
             'test_matching_copy_succeeds_silently'),
            (counter, counter.CounterTimingBlockTests, 2, 'counter timing recipe',
             'test_success_writes_tcl_and_runs_both_tools_in_order'),
            (jobs, jobs.LibreLaneCounterJobsGuideTests, 2, 'LibreLane counter recipe',
             'test_counter_receives_the_callers_budget_or_the_default'),
            (markers, markers.LibreLaneDRCViewGuideTests, 2, 'LibreLane marker recipe',
             'test_opens_markers_from_the_same_run_at_either_step_number'),
            (inverter, inverter.PexInverterRecipeTests, 2, 'inverter extraction recipe',
             'test_success_extracts_the_fresh_layout'),
            (techlef, techlef.TechLEFCommandGuideTests, 2, 'technology LEF recipe',
             'test_writes_documented_technology_lef'),
        )
        for module, cls, seconds, operation, method in cases:
            with self.subTest(operation=operation):
                fixture = cls(method)
                try:
                    fixture.setUp()
                    assert_guarded_command(self, self.root/module.__name__, module, 'REPLAY_SECONDS',
                                           seconds, operation, getattr(fixture, method))
                finally:
                    fixture.doCleanups()

    def test_bootstrap_and_installed_readers_stop_their_children_on_a_hang(self):
        from tests import sram_views_native as sram
        from tests import test_hvt_install as hvt
        from tests import test_klayout_python as klayout
        from tests import test_python_requirement as python

        with mock.patch.object(sram, 'executable', return_value=sys.executable):
            cases = (
                (sys.modules[__name__], 'COMMAND_SECONDS', 4, 'bootstrap',
                 lambda: self.invoke([sys.executable, ENV/"check_tools.py", "--prefix", self.root])),
                (python, 'REFUSAL_SECONDS', 1.25, 'Python entry point refusal',
                 lambda: python.run_old_entry_point(Path('tools/zpdk45_lvs.py'), "pass")),
                (klayout, 'COMPILE_SECONDS', 10, r'KLayout Python 3\.9 compile',
                 lambda: klayout.compile_sources([sys.executable, self.root/'probe.py'], self.root)),
                (hvt, 'SELECTOR_SECONDS', 2.6, 'HVT selector inventory',
                 lambda: hvt.selector_inventory(self.root/'inv_hvt.cdl', self.root)),
                (sram, 'YOSYS_VERSION_SECONDS', 2, 'SRAM Yosys version probe',
                 lambda: sram.yosys_version(self.root)),
            )
            for module, setting, seconds, operation, invoke in cases:
                with self.subTest(operation=operation):
                    assert_guarded_command(self, self.root/setting, module, setting, seconds, operation, invoke)

    def test_guard_reaps_its_detached_processes(self):
        self.assertEqual(REAP_SECONDS, 10)
        marker = self.root/'detached-pids'
        with self.assertRaisesRegex(FixtureHang, 'fixture command hung'):
            guarded_run(detached_sleeping_tree(marker), operation='fixture command',
                        timeout=.45, capture_output=True)
        assert_detached_tree_reaped(self, marker)

    def test_supervisor_exit_zero_requires_launch_acknowledgment(self):
        from tests import hvt_fit_fixture

        supervisor = self.root/'early-supervisor.py'
        supervisor.write_text('raise SystemExit(0)\n')
        marker = self.root/'tool-ran'
        command = [sys.executable, '-c', f'from pathlib import Path; Path({str(marker)!r}).touch()']
        with (mock.patch.object(hvt_fit_fixture, '__file__', str(supervisor)),
              self.assertRaisesRegex(AssertionError, 'supervisor exited with status 0 without acknowledging launch')):
            guarded_run(command, operation='fixture launch control', timeout=COMMAND_SECONDS, check=True)
        self.assertFalse(marker.exists())

    def test_supervisor_nonzero_prelaunch_exit_is_not_a_tool_failure(self):
        from tests import hvt_fit_fixture

        supervisor = self.root/'failed-supervisor.py'
        supervisor.write_text('raise SystemExit(7)\n')
        for script, status in ((supervisor, 7), (self.root/'missing-supervisor.py', 2)):
            command = [sys.executable, '-c', f'raise SystemExit({status})']
            with (self.subTest(status=status),
                  mock.patch.object(hvt_fit_fixture, '__file__', str(script)),
                  self.assertRaisesRegex(AssertionError, f'supervisor exited with status {status} '
                                         'without acknowledging launch')):
                guarded_run(command, operation='fixture failure stub', timeout=COMMAND_SECONDS, capture_output=True)

    def test_supervisor_acknowledgment_without_tool_completion_is_refused(self):
        from tests import hvt_fit_fixture

        supervisor = self.root/'premature-supervisor.py'
        marker = self.root/'tool-pid'
        supervisor.write_text(f"""
import os
from pathlib import Path
import runpy
import subprocess
from time import sleep

def exit_without_waiting(_process):
    while not Path({str(marker)!r}).exists():
        sleep(.01)
    os._exit(0)

subprocess.Popen.wait = exit_without_waiting
runpy.run_path({hvt_fit_fixture.__file__!r}, run_name='__main__')
""")
        command = [sys.executable, '-c', f"""
import os
from pathlib import Path
from time import sleep

Path({str(marker)!r}).write_text(str(os.getpid()))
sleep(30)
raise SystemExit(7)
"""]
        with (mock.patch.object(hvt_fit_fixture, '__file__', str(supervisor)),
              self.assertRaisesRegex(AssertionError, 'supervisor exited with status 0 without recording tool completion')):
            guarded_run(command, operation='fixture completion control', timeout=COMMAND_SECONDS, check=True)
        assert_reaped(self, int(marker.read_text()))

    def test_tool_signal_status_survives_the_callers_blocked_signal(self):
        command = [sys.executable, '-c', """
import signal
signal.signal(signal.SIGTERM, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
signal.raise_signal(signal.SIGTERM)
"""]
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            result = guarded_run(command, operation='fixture signal control', timeout=COMMAND_SECONDS)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        self.assertEqual(result.returncode, -signal.SIGTERM)

    def assert_unresponsive_supervisor_reaped(self, suspend, *, stop_watchdog=False):
        from tests import hvt_fit_fixture

        self.assertEqual(REAP_SECONDS, 10)
        supervisor = self.root/'unresponsive-supervisor.py'
        supervisor_pid = self.root/'supervisor-pid'
        watchdog_pid = self.root/'watchdog-pid'
        tool_pids = self.root/'tool-pids'
        supervisor.write_text(f"""
import os
from pathlib import Path
import runpy
import signal
import subprocess
from time import sleep

def withhold_exit(_process):
    tools = Path({str(tool_pids)!r})
    while not tools.exists() or len(tools.read_text().split()) != 3:
        sleep(.01)
    suspend = {suspend!r}
    if not suspend:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path({str(supervisor_pid)!r}).write_text(str(os.getpid()))
    if {stop_watchdog!r}:
        watchdog = os.getppid()
        Path({str(watchdog_pid)!r}).write_text(str(watchdog))
        os.kill(watchdog, signal.SIGSTOP)
    if suspend:
        signal.raise_signal(signal.SIGSTOP)
    while True:
        signal.pause()

subprocess.Popen.wait = withhold_exit
runpy.run_path({hvt_fit_fixture.__file__!r}, run_name='__main__')
""")
        with (mock.patch.object(hvt_fit_fixture, '__file__', str(supervisor)),
              mock.patch.object(hvt_fit_fixture, 'REAP_SECONDS', 1),
              self.assertRaisesRegex(FixtureHang, r'^fixture supervisor control hung')):
            guarded_run(detached_sleeping_tree(tool_pids), operation='fixture supervisor control',
                        timeout=2, capture_output=True, check=True)
        assert_reaped(self, int(supervisor_pid.read_text()))
        assert_detached_tree_reaped(self, tool_pids)
        if stop_watchdog:
            assert_reaped(self, int(watchdog_pid.read_text()))

    def test_watchdog_reaps_blocked_supervisor_and_tool_processes(self):
        self.assert_unresponsive_supervisor_reaped(suspend=False)

    def test_watchdog_reaps_stopped_supervisor_and_tool_processes(self):
        self.assert_unresponsive_supervisor_reaped(suspend=True)

    def test_caller_reaps_stopped_watchdog_supervisor_and_detached_children(self):
        self.assert_unresponsive_supervisor_reaped(suspend=True, stop_watchdog=True)

    def test_guard_preserves_slow_success_and_a_fixture_failure(self):
        from tests import hvt_fit_fixture

        self.assertEqual(REAP_SECONDS, 10)
        for code in (0, 7):
            with self.subTest(code=code):
                command = [sys.executable, '-c',
                           f'import time; time.sleep(.2); print("fixture result"); raise SystemExit({code})']
                result = guarded_run(command, operation='fixture exit control', timeout=COMMAND_SECONDS,
                                     text=True, capture_output=True)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "fixture result\n", ""))

        startup = self.root/'delayed-supervisor.py'
        startup.write_text(
            'import runpy\nfrom time import sleep\nsleep(.5)\n'
            f'runpy.run_path({hvt_fit_fixture.__file__!r}, run_name="__main__")\n'
        )
        with mock.patch.object(hvt_fit_fixture, '__file__', str(startup)):
            result = guarded_run(['/bin/echo', 'fixture result'], operation='fixture startup control',
                                 timeout=.2, text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout, 'fixture result\n')


class ToolProject(SharedKitFixture, WorkspaceTest):
    fixture_paths = ('env', 'Makefile')

    def setUp(self):
        super().setUp()
        writable = ('env/Containerfile', 'env/librelane.lock.json', 'env/tools.lock.json')
        self.project = self.overlay(self.source, self.root/'project', writable=writable,
                                    local=True, executables=self.executables)
        self.env = self.project/'env'
        self.cache = self.root/'cache'
        self.cache.mkdir()


class ToolPrefixTest(ToolProject):
    def setUp(self):
        super().setUp()
        record_path = self.project / lock.LIBRELANE_SOURCE
        record_path.parent.mkdir()
        digital = "sources/openroad-orfs-26Q2.json"
        shutil.copyfile(ROOT / digital, self.project / digital)
        record = json.loads((ROOT / lock.LIBRELANE_SOURCE).read_text())
        # Test the production file checks without requiring downloaded wheels.
        pins = {item["filename"]: item for item in self.data["inputs"] + self.wheel_data["inputs"]
                if "filename" in item}
        for package in record["packages"]:
            filename = package["filename"]
            payload = ("project wheel fixture: " + filename).encode()
            (self.cache / filename).write_bytes(payload)
            package["sha256"] = hashlib.sha256(payload).hexdigest()
            pins[filename]["sha256"] = package["sha256"]
        write_json(record_path, record)
        write_json(self.env / "tools.lock.json", self.data)
        write_json(self.env / "librelane.lock.json", self.wheel_data)

    def fake_prefix(self, versions=None, outputs=None, codes=None, *, tk_version=8.6,
                    tcl_init_error=False, tcl_result="5"):
        prefix = self.root / "prefix"
        shutil.copytree(self.cache, prefix / lock.LIBRELANE_WHEEL_DIR, dirs_exist_ok=True)
        binary = prefix / "bin"
        binary.mkdir(parents=True, exist_ok=True)
        versions = versions or dict(python="3.12.15", numpy="2.5.4", scipy="1.18.1", klayout="0.30.7")
        executable(binary / "python", "import importlib.metadata, platform, sys, types\n"
                   "assert sys.argv[1:3] == ['-I', '-c']\n"
                   f"versions = {versions!r}\n"
                   "platform.python_version = lambda: versions['python']\n"
                   "importlib.metadata.version = versions.__getitem__\n"
                   "def tcl():\n"
                   f"    if {tcl_init_error!r}:\n"
                   "        raise RuntimeError('Tcl initialization failed')\n"
                   f"    return types.SimpleNamespace(eval=lambda expression: {tcl_result!r})\n"
                   f"tk_version = {tk_version!r}\n"
                   "sys.modules['tkinter'] = (None if tk_version is None\n"
                   "                          else types.SimpleNamespace(TkVersion=tk_version, Tcl=tcl))\n"
                   "exec(sys.argv[3])\n")
        reports = dict(klayout="KLayout 0.30.7\n", ngspice="** ngspice-44.2 : Circuit simulator\n",
                       xschem="XSCHEM V3.4.7\n", netgen="Netgen 1.5.328 compiled on date\n",
                       openroad="26Q1-2938-g0e2d771c5e\n", sta="3.1.0\n",
                       yosys="Yosys 0.63+post (git sha1 d3e297fcd)\n", **{"yosys-abc": "ABC\n"})
        reports.update(outputs or {})
        for name, output in reports.items():
            # Xschem really reports its version on stderr.
            body = "import sys\nsys.stderr.write(" if name == "xschem" else "import sys\nsys.stdout.write("
            body += repr(output) + ")\nsys.exit(" + str((codes or {}).get(name, 0)) + ")\n"
            executable(binary / name, body)
        runtime = prefix / digital_tools.RUNTIME
        if runtime.exists():
            shutil.rmtree(runtime)
        for name, path in digital_tools.PROGRAMS.items():
            target = runtime / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(binary / name, target)
        loader = runtime / digital_tools.LOADER
        loader.parent.mkdir(parents=True, exist_ok=True)
        loader.write_bytes(b'project loader fixture')
        pin = next(item for item in self.data['inputs'] if item['name'] == 'openroad')
        record = digital_tools.image_inventory(runtime, pin['sha256'])
        for name, path in digital_tools.PROGRAMS.items():
            target = runtime / path
            target.rename(target.with_name(name + '.bin'))
            shutil.copyfile(loader, target.parent / '.image-loader')
        (runtime / digital_tools.INVENTORY).write_text(json.dumps(record))
        return prefix


class VersionTests(ToolPrefixTest):
    def run_version_check(self, prefix, **kwargs):
        return self.invoke([sys.executable, self.env / "check_tools.py", "--prefix", prefix], **kwargs)

    def test_all_versions_and_stderr(self):
        # Use a distinctive project value to check that the report comes from the prefix Python.
        prefix = self.fake_prefix(tk_version=8.7)
        result = self.run_version_check(prefix)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count(" OK"), 12)
        self.assertIn("Tk: 8.7 OK", result.stdout)

    def test_tk_rejects_missing_packages_or_failed_initialization(self):
        cases = (
            (dict(tk_version=None), "ModuleNotFoundError"),
            (dict(tcl_init_error=True), "Tcl initialization failed"),
            (dict(tcl_result="4"), "unexpected Tcl evaluation result"),
        )
        for options, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                prefix = self.fake_prefix(**options)
                result = self.invoke(["make", "tools-check", f"TOOLS_PREFIX={prefix}"], cwd=self.project)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Tk: FAIL: LibreLane requires tkinter from python3.12-tkinter.", result.stdout)
                self.assertIn(diagnostic, result.stdout)

    def test_missing_or_changed_librelane_wheel_is_rejected(self):
        prefix = self.fake_prefix()
        wheels = sorted((prefix / lock.LIBRELANE_WHEEL_DIR).iterdir())
        self.assertEqual(len(wheels), 29)
        command = [sys.executable, self.env / "check_tools.py", "--prefix", prefix]
        result = self.run_version_check(prefix)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("LibreLane wheels: SHA-256 verified", result.stdout)

        # All 58 cases change only wheel entries. Reuse the real version
        # probes for the unchanged executables while running the CLI again.
        capture = check_tools.capture

        @cache
        def capture_version(argv, stdin=None):
            return capture(argv, stdin)

        self.enterContext(mock.patch.object(check_tools, "capture",
                                          side_effect=lambda argv, stdin=None: capture_version(tuple(argv), stdin)))
        self.enterContext(mock.patch.multiple(lock, DEFAULT_LOCK=self.env / "tools.lock.json",
                                             LIBRELANE_LOCK=self.env / "librelane.lock.json"))
        self.enterContext(mock.patch.object(sys, "argv", list(map(str, command[1:]))))
        for path in wheels:
            original = path.read_bytes()
            try:
                path.unlink()
                for problem, diagnostic in (
                    ("missing", "LibreLane wheels: FAIL: [Errno 2]"),
                    ("changed", "LibreLane wheels: FAIL: SHA-256 mismatch: " + path.name),
                ):
                    with self.subTest(wheel=path.name, problem=problem):
                        if problem == "changed":
                            path.write_bytes(b"changed wheel")
                        with redirect_stdout(io.StringIO()) as output:
                            verdict = check_tools.main()
                        self.assertEqual(verdict, 1, output.getvalue())
                        self.assertIn(diagnostic, output.getvalue())
                        self.assertIn(path.name, output.getvalue())
            finally:
                path.write_bytes(original)

    def test_extra_librelane_wheel_directory_entry_is_rejected(self):
        prefix = self.fake_prefix()
        command = [sys.executable, self.env / "check_tools.py", "--prefix", prefix]
        extra = prefix / lock.LIBRELANE_WHEEL_DIR / "unexpected.txt"
        extra.write_text("unexpected wheel directory entry")
        result = self.invoke(command)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("LibreLane wheels: FAIL: unexpected directory entries: " + extra.name,
                      result.stdout)
        extra.unlink()
        result = self.invoke(command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_installed_xschem_documentation_and_examples_are_rejected(self):
        prefix = self.fake_prefix()
        documentation = prefix / "share" / "doc" / "xschem"
        documentation.mkdir(parents=True)
        (documentation / "example.cir").write_text("project test circuit\n")
        result = self.run_version_check(prefix)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("xschem documentation/examples: FAIL", result.stdout)
        shutil.rmtree(documentation)
        result = self.run_version_check(prefix)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_wrong_lock_version_for_every_checked_tool(self):
        prefix = self.fake_prefix()
        for name in ("python", "numpy", "scipy", "klayout-python", "klayout", "ngspice", "xschem", "netgen"):
            with self.subTest(name=name):
                changed = copy.deepcopy(self.data)
                next(i for i in changed["inputs"] if i["name"] == name)["version"] = "99.99.99"
                altered = self.root / "wrong.lock.json"
                write_json(altered, changed)
                result = self.invoke(["make", "tools-check", "PYTHON=" + sys.executable,
                                      "TOOLS_PREFIX=" + str(prefix),
                                      "TOOLS_LOCK=" + str(altered)], cwd=self.project)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(name + ":", result.stdout)
                self.assertIn("FAIL", result.stdout)

    def test_version_prefix_is_not_a_match(self):
        prefix = self.fake_prefix(outputs={"ngspice": "ngspice-44.20"})
        result = self.run_version_check(prefix)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ngspice: 44.20", result.stdout)

    def test_missing_binary_never_falls_back_to_path(self):
        prefix = self.fake_prefix()
        (prefix / "bin" / "ngspice").rename(prefix / "bin" / "other-ngspice")
        fallback = self.root / "path"
        fallback.mkdir()
        executable(fallback / "ngspice", "print('ngspice-44.2')\n")
        environment = dict(os.environ, PATH=str(fallback) + os.pathsep + os.environ["PATH"])
        result = self.run_version_check(prefix, env=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ngspice: FAIL", result.stdout)

    def test_error_exit_cannot_pass_with_a_version_banner(self):
        result = self.run_version_check(self.fake_prefix(codes={"xschem": 1}))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("xschem: FAIL", result.stdout)

    def test_unparseable_or_conflicting_output_fails(self):
        for output in ("", "KLayout version unknown", "KLayout 0.30.7\nKLayout 0.30.8\n"):
            with self.subTest(output=output):
                result = self.invoke([sys.executable, self.env / "check_tools.py", "--prefix",
                                      self.fake_prefix(outputs={"klayout": output})])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("klayout: FAIL", result.stdout)

    def test_timeout_is_failure_and_other_tools_still_checked(self):
        with mock.patch.object(check_tools, "capture", side_effect=subprocess.TimeoutExpired("test", 30)):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertFalse(check_tools.check(self.root, self.data["inputs"]))
        self.assertIn("netgen: FAIL", output.getvalue())

    def test_version_probe_guard_reaps_detached_children_before_continuing(self):
        prefix = self.fake_prefix()
        marker = self.root / "probe-tree"
        native = check_tools._run_native
        scratch = []

        def launch(command, operation, timeout, **options):
            self.assertEqual(timeout, check_tools.VERSION_HANG_SECONDS)
            if operation == "ngspice version probe":
                scratch.append(Path(options["cwd"]))
                return native(detached_sleeping_tree(marker), operation, .65, **options)
            return native(command, operation, timeout, **options)

        with (mock.patch.multiple(check_tools.lock, DEFAULT_LOCK=self.env / "tools.lock.json",
                                  LIBRELANE_LOCK=self.env / "librelane.lock.json"),
              mock.patch.object(check_tools, "_run_native", side_effect=launch),
              mock.patch("sys.stdout", new_callable=io.StringIO) as output):
            self.assertFalse(check_tools.check(prefix, self.data["inputs"]))
        self.assertIn("LibreLane wheels: SHA-256 verified", output.getvalue())
        self.assertIn("ngspice version probe hung", output.getvalue())
        self.assertRegex(output.getvalue(), r"netgen: .* OK")
        assert_detached_tree_reaped(self, marker)
        sandbox, = scratch
        self.assertFalse(sandbox.exists())

    def test_slow_version_probe_still_requires_the_pinned_banner(self):
        prefix = self.fake_prefix()
        binary = prefix / "bin/ngspice"
        pin = next(row for row in self.data["inputs"] if row["name"] == "ngspice")
        for version, expected in ((pin["version"], True), ("0.0", False)):
            with self.subTest(version=version):
                executable(binary, f"import time\ntime.sleep(0.12)\nprint('ngspice-{version}')\n")
                result = self.run_version_check(prefix)
                self.assertEqual(result.returncode, 0 if expected else 1, result.stdout + result.stderr)
                self.assertIn("ngspice: " + version, result.stdout)

    def test_child_configuration_is_disposable_and_caller_environment_is_unchanged(self):
        binary = self.root / "configuration-probe"
        executable(binary, "import os, pathlib\n"
                   "scratch = pathlib.Path.home()\n"
                   "assert scratch == pathlib.Path.cwd()\n"
                   "scratch.joinpath('.tool-state').write_text('temporary configuration')\n"
                   "print(scratch)\n")
        original = dict(os.environ)
        scratch = Path(check_tools.capture([binary]).strip())
        self.assertEqual(dict(os.environ), original)
        self.assertEqual(scratch.parent, ROOT / "build")
        self.assertFalse(scratch.exists())


class WheelInstallTests(ToolPrefixTest):
    def test_wheels_only_copies_the_bundle_and_refuses_missing_or_changed_input(self):
        prefix = self.root / "existing-prefix"
        prefix.mkdir()
        marker = prefix / "keep"
        marker.write_text("existing installation")
        command = [self.env / "install-tools.sh", "--cache", self.cache,
                   "--prefix", prefix, "--librelane-wheels-only"]
        destination = prefix / lock.LIBRELANE_WHEEL_DIR
        expected = {path.name: path.read_bytes() for path in self.cache.iterdir()}
        self.assertEqual(len(expected), 29)

        result = self.invoke(command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in destination.iterdir()}, expected)
        filename = sorted(expected)[-1]
        wheel = self.cache / filename
        wheel.unlink()
        result = self.invoke(command)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No such file", result.stderr)
        self.assertIn(filename, result.stderr)
        wheel.write_bytes(b"changed wheel")
        result = self.invoke(command)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("SHA-256 mismatch: " + filename, result.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in destination.iterdir()}, expected)
        self.assertEqual(marker.read_text(), "existing installation")


class CacheTests(ToolProject):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cache_locks = [json.loads(path.read_text()) for path in (lock.DEFAULT_LOCK, lock.LIBRELANE_LOCK)]
        directory = cls.fixture_root / "archive-inputs"
        directory.mkdir()
        for item in cls.cache_locks[0]["inputs"] + cls.cache_locks[1]["inputs"]:
            archive = directory / item.get("filename", "")
            if item["kind"] == "file":
                payload = ("test-only input: " + item["name"]).encode()
                archive.write_bytes(payload)
                item["sha256"] = hashlib.sha256(payload).hexdigest()
            elif item["kind"] == "image":
                item["sha256"] = oci_archive(archive)
                item["image"] = item["image"].split("@")[0] + "@sha256:" + item["sha256"]
        cls.archives = cls.seal(directory, "tool-archives")

    def setUp(self):
        super().setUp()
        self.data, self.wheel_data = copy.deepcopy(self.cache_locks)
        # Cache controls unlink or overwrite inputs, so use private file copies.
        for pin in self.data["inputs"] + self.wheel_data["inputs"]:
            if pin["kind"] in {"file", "image"}:
                name = pin["filename"]
                shutil.copyfile(self.archives / name, self.cache / name)
        self.lock_path = self.root / "test.lock.json"
        write_json(self.lock_path, self.data)
        write_json(self.env / "librelane.lock.json", self.wheel_data)
        self.fetch = [self.env / "fetch.sh", self.cache, "--lock", self.lock_path]

    def test_full_fetch_verifies_and_skips_without_network(self):
        fake_path = self.root / "network"
        fake_path.mkdir()
        for name in ("curl", "skopeo", "dnf"):
            executable(fake_path / name, "raise SystemExit('network command must not run')\n")
        result = self.invoke(["make", "fetch", "TOOLS_CACHE=" + str(self.cache),
                              "TOOLS_LOCK=" + str(self.lock_path)], cwd=self.project,
                             env=dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        downloads = sum(item["kind"] != "distribution"
                        for item in self.data["inputs"] + self.wheel_data["inputs"])
        self.assertEqual(result.stdout.count("verified "), 2 * downloads)

    def test_fetch_and_install_refuse_corruption_before_network_or_build(self):
        prefix = self.root / "uncreated-prefix"
        install = [self.env / "install-tools.sh", "--cache", self.cache, "--prefix", prefix,
                   "--lock", self.lock_path]
        for data in (self.data, self.wheel_data):
            # Corrupt the last file to check that validation happens before building.
            filename = [i["filename"] for i in data["inputs"] if i["kind"] == "file"][-1]
            target = self.cache / filename
            payload = target.read_bytes()
            target.write_bytes(b"corrupted cache input")
            try:
                for command in (self.fetch, install):
                    with self.subTest(command=command[0], filename=filename):
                        result = self.invoke(command)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("SHA-256 mismatch: " + filename, result.stderr)
                        self.assertFalse(prefix.exists())
            finally:
                target.write_bytes(payload)

    def test_fetch_checks_librelane_cache_before_downloading_a_tool(self):
        (self.cache / self.data["inputs"][0]["filename"]).unlink()
        wheel = self.cache / self.wheel_data["inputs"][-1]["filename"]
        wheel.write_bytes(b"corrupted wheel")
        fake_path = self.root / "network"
        fake_path.mkdir()
        executable(fake_path / "curl", "raise SystemExit('network command must not run')\n")
        result = self.invoke(self.fetch, env=dict(
            os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch: " + wheel.name, result.stderr)

    def test_missing_input_cannot_be_installed(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "file")
        (self.cache / item["filename"]).unlink()
        result = self.invoke([self.env / "install-tools.sh", "--cache", self.cache,
                              "--prefix", self.root / "prefix", "--lock", self.lock_path])
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "prefix").exists())

    def test_corrupt_image_layer_and_wrong_manifest_rejected(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "image")
        image = self.cache / item["filename"]
        oci_archive(image, corrupt=True)
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            lock.verify_input(item, image)
        oci_archive(image)
        with self.assertRaisesRegex(ValueError, "manifest"):
            lock.verify_image(image, "0" * 64)

    def test_native_cache_does_not_require_images(self):
        for item in self.data["inputs"]:
            if item["kind"] == "image":
                (self.cache / item["filename"]).unlink()
        result = self.invoke([*self.fetch, "--files-only"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_download_is_verified_before_it_is_cached(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "file")
        (self.cache / item["filename"]).unlink()
        fake_path = self.root / "network"
        fake_path.mkdir()
        executable(fake_path / "curl", "import pathlib, sys\n"
                   "pathlib.Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'bad download')\n")
        result = self.invoke(self.fetch,
                             env=dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertFalse((self.cache / item["filename"]).exists())
        self.assertEqual(list(self.cache.glob(".fetch.*")), [])

    def test_verified_download_is_cached_and_second_fetch_skips_it(self):
        items = (self.data["inputs"][0], self.wheel_data["inputs"][0])
        payloads = {}
        for item in items:
            target = self.cache / item["filename"]
            payloads[item["url"]] = target.read_bytes()
            target.unlink()
        fake_path = self.root / "network"
        fake_path.mkdir()
        marker = self.root / "downloaded"
        executable(fake_path / "curl", "import pathlib, sys\n"
                   + "pathlib.Path(" + repr(str(marker)) + ").open('a').write('once\\n')\n"
                   + "pathlib.Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes("
                   + repr(payloads) + "[sys.argv[-1]])\n")
        environment = dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"])
        for _ in range(2):
            result = self.invoke(self.fetch, env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for item in items:
            self.assertEqual((self.cache / item["filename"]).read_bytes(), payloads[item["url"]])
        self.assertEqual(marker.read_text(), "once\nonce\n")

    def test_make_image_rejects_bad_inputs_before_podman(self):
        fake_path = self.root / "network"
        fake_path.mkdir()
        marker = self.root / "podman-invoked"
        executable(fake_path / "podman", "import pathlib\npathlib.Path(" + repr(str(marker)) + ").touch()\n")
        environment = dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"])
        for item in (self.data["inputs"][0], self.wheel_data["inputs"][-1]):
            with self.subTest(filename=item["filename"]):
                target = self.cache / item["filename"]
                payload = target.read_bytes()
                target.write_bytes(b"corrupted input")
                try:
                    result = self.invoke(["make", "image", "TOOLS_CACHE=" + str(self.cache),
                                          "TOOLS_LOCK=" + str(self.lock_path)], cwd=self.project,
                                         env=environment)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("SHA-256 mismatch: " + target.name, result.stderr)
                    self.assertFalse(marker.exists())
                finally:
                    target.write_bytes(payload)

    def test_image_context_and_prefix_are_passed_to_podman(self):
        project = self.project
        fixture_env = self.env
        (project / "sources").mkdir()
        shutil.copyfile(ROOT / "sources/openroad-orfs-26Q2.json",
                        project / "sources/openroad-orfs-26Q2.json")
        shutil.copyfile(ROOT / lock.LIBRELANE_SOURCE, project / lock.LIBRELANE_SOURCE)
        base = next(i for i in self.data["inputs"] if i["name"] == "almalinux")
        recipe = fixture_env / "Containerfile"
        contents = recipe.read_text().splitlines()
        base_line = next(index for index, line in enumerate(contents) if line.startswith("FROM "))
        contents[base_line] = "FROM " + base["image"]
        locked_recipe = "\n".join(contents[base_line:]) + "\n"
        contexts = []

        def podman(command, **kwargs):
            self.assertTrue(kwargs["check"])
            if command[1] == "load":
                self.assertEqual(command, ["podman", "load", "--input", str(self.cache / base["filename"])])
            else:
                self.assertEqual(command[:4], ["podman", "build", "--pull=never", "--tag"])
                self.assertIn("zpdk45-tools", command)
                labels = {command[index + 1] for index, arg in enumerate(command) if arg == "--label"}
                self.assertEqual(labels, {
                    "org.zpdk45.tools-lock-sha256=" + hashlib.sha256(self.lock_path.read_bytes()).hexdigest(),
                    "org.zpdk45.librelane-lock-sha256=" + hashlib.sha256(
                        (self.env / "librelane.lock.json").read_bytes()).hexdigest(),
                })
                self.assertIn("TOOLS_PREFIX=/opt/zpdk45/custom/tools", command)
                context = Path(command[-1])
                contexts.append(context)
                self.assertEqual(json.loads((context / "env/tools.lock.json").read_text()), self.data)
                self.assertEqual((context / "env/librelane.lock.json").read_bytes(),
                                 (self.env / "librelane.lock.json").read_bytes())
                self.assertEqual((context / "Makefile").read_bytes(), (ROOT / "Makefile").read_bytes())
                self.assertEqual((context / lock.LIBRELANE_SOURCE).read_bytes(),
                                 (ROOT / lock.LIBRELANE_SOURCE).read_bytes())
                expected = {i["filename"] for i in self.data["inputs"] + self.wheel_data["inputs"]
                            if i["kind"] == "file" or i["name"] == "openroad"}
                self.assertEqual({p.name for p in (context / "cache").iterdir()}, expected)
                volume = command[command.index("--volume") + 1]
                self.assertEqual(volume, str(context / "cache") + ":/opt/zpdk45/cache:ro,Z")
                for filename in expected:
                    copied = context / "cache" / filename
                    original = self.cache / filename
                    self.assertEqual(copied.read_bytes(), original.read_bytes())
                    self.assertFalse(copied.samefile(original))
                    self.assertFalse(copied.is_symlink())

        with mock.patch.object(image_builder, "__file__", str(fixture_env / "image.py")), \
             mock.patch.object(sys, "argv", ["image.py", "--cache", str(self.cache),
                                            "--prefix", "custom/tools", "--lock", str(self.lock_path)]), \
             mock.patch.object(image_builder.subprocess, "run", side_effect=podman), \
             mock.patch("sys.stdout", new_callable=io.StringIO):
            for preamble in ("# Container build recipe\n", "\n"):
                with self.subTest(preamble=preamble):
                    recipe.write_text(preamble + locked_recipe)
                    image_builder.main()
        self.assertEqual(len(contexts), 2)
        self.assertTrue(all(not context.exists() for context in contexts))

    def test_image_rejects_an_earlier_instruction_or_a_different_base(self):
        base = next(i for i in self.data["inputs"] if i["name"] == "almalinux")
        fixture_env = self.env
        with mock.patch.object(image_builder, "__file__", str(fixture_env / "image.py")), \
             mock.patch.object(sys, "argv", ["image.py", "--cache", str(self.cache),
                                            "--prefix", "custom/tools", "--lock", str(self.lock_path)]), \
             mock.patch.object(image_builder.subprocess, "run") as podman:
            for instructions in (f'ARG TEST=1\nFROM {base["image"]}\n', 'FROM another-image\n'):
                with self.subTest(instructions=instructions):
                    (fixture_env / "Containerfile").write_text("# Container build recipe\n\n" + instructions)
                    with self.assertRaisesRegex(ValueError, "^Containerfile FROM does not match the lock$"):
                        image_builder.main()
            podman.assert_not_called()

    def image_directory(self, image):
        directory = self.root / "image-directory"
        directory.mkdir(exist_ok=True)
        with tarfile.open(image) as archive:
            index = json.load(archive.extractfile("index.json"))
            identity = index["manifests"][0]["digest"].split(":")[1]
            for member in archive.getmembers():
                if member.name.startswith("blobs/sha256/"):
                    payload = archive.extractfile(member).read()
                    name = Path(member.name).name
                    (directory / name).write_bytes(payload)
                    if name == identity:
                        (directory / "manifest.json").write_bytes(payload)
        return directory

    def test_image_download_preserves_the_manifest_and_cached_blobs(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "image")
        target = self.cache / item["filename"]
        directory = self.image_directory(target)
        target.unlink()
        fake_path = self.root / "network"
        fake_path.mkdir()
        executable(fake_path / "skopeo", "import shutil, sys\n"
                   "assert '--preserve-digests' in sys.argv and '--all' in sys.argv\n"
                   "assert sys.argv[-1].startswith('dir:')\n"
                   + "shutil.copytree(" + repr(str(directory))
                   + ", sys.argv[-1][4:], dirs_exist_ok=True)\n")
        result = self.invoke(self.fetch,
                             env=dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lock.verify_input(item, target)
        self.assertEqual(list(self.cache.glob(".image.*")), [])

    def test_docker_manifest_is_not_converted_and_wrong_manifest_is_rejected(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "image").copy()
        source = self.root / "docker-image.tar"
        item["sha256"] = oci_archive(source, media="application/vnd.docker.distribution.manifest.v2+json")
        directory = self.image_directory(source)
        packed = self.root / "packed-image.tar"
        archive_image.pack_image(directory, packed, item)
        lock.verify_input(item, packed)
        with tarfile.open(packed) as archive:
            index = json.load(archive.extractfile("index.json"))
        self.assertEqual(index["manifests"][0]["mediaType"], "application/vnd.docker.distribution.manifest.v2+json")
        (directory / "manifest.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "manifest"):
            archive_image.pack_image(directory, packed, item)


class RecipeTests(WorkspaceTest):
    def assert_source_hash(self, item, record):
        if item["source"] == lock.LIBRELANE_SOURCE:
            record = next(package for package in record["packages"]
                          if "librelane-wheel-" + package["name"] == item["name"])
        self.assertEqual(item["sha256"], record.get("source_sha256", record.get("sha256")))

    def test_lock_and_source_records_agree(self):
        for item in lock.load_lock() + lock.load_lock(lock.LIBRELANE_LOCK):
            record = json.loads(ROOT.joinpath(item["source"]).read_text())
            self.assertTrue(record["license"])
            self.assertEqual(record["status"], "ADMITTED")
            self.assertIs(record["redistributed"], False)
            if item["kind"] == "distribution":
                self.assertEqual(record["kind"], "DISTRIBUTION_PACKAGE")
                for field in ("package", "version", "version_match", "license"):
                    self.assertEqual(record[field], item[field])
                origin = json.loads(ROOT.joinpath(record["origin_record"]).read_text())
                base = next(i for i in self.data["inputs"] if i["name"] == "almalinux")
                self.assertEqual(record["origin_record"], base["source"])
                self.assertEqual(record["base_image"], origin["image"])
                self.assertEqual(record["base_image"], base["image"])
            else:
                self.assertEqual(record["kind"], "TOOL_DISTRIBUTION")
            if item["name"] == "klayout":
                record = record["application"]
            elif item["name"] == "klayout-key":
                record = record["application"]["signing_key"]
            if item["kind"] != "distribution":
                self.assert_source_hash(item, record)
            if "commit" in item:
                self.assertEqual(item["commit"], record["commit"])

    def test_wheel_hash_agreement_uses_package_hash(self):
        record = json.loads((ROOT / lock.LIBRELANE_SOURCE).read_text())
        item = next(item for item in lock.load_lock(lock.LIBRELANE_LOCK)
                    if item["name"] == "librelane-wheel-librelane")
        self.assert_source_hash(item, record)
        package = next(package for package in record["packages"] if package["name"] == "librelane")
        package["sha256"] = "0" * 64
        self.assertEqual(record["sha256"], item["sha256"])
        with self.assertRaises(AssertionError):
            self.assert_source_hash(item, record)

    def test_locked_librelane_wheel_set_matches_source_record(self):
        inputs = lock.load_lock()
        wheel_inputs = lock.load_lock(lock.LIBRELANE_LOCK)
        self.assertEqual(len(wheel_inputs), 28)
        self.assertFalse(any(item["name"].startswith("librelane-wheel-") for item in inputs))
        klayout = next(item for item in inputs if item["name"] == "klayout-python")
        wheels = lock.librelane_wheel_inputs(inputs, wheel_inputs)
        self.assertEqual(len(wheels), 29)
        self.assertCountEqual(wheels, [*wheel_inputs, klayout])
        for field in ("name", "filename", "url", "sha256", "license", "source", "kind", "distribution"):
            with self.subTest(field=field):
                changed = copy.deepcopy(wheel_inputs)
                wheel = next(item for item in changed if item["name"] == "librelane-wheel-anyio")
                wheel[field] = "wrong"
                with self.assertRaisesRegex(ValueError, "LibreLane wheel lock and source record"):
                    lock.librelane_wheel_inputs(inputs, changed)
        for name in ("librelane-wheel-anyio", "klayout-python"):
            with self.subTest(name=name, field="version"):
                changed_tools = copy.deepcopy(inputs)
                changed_wheels = copy.deepcopy(wheel_inputs)
                wheel = next(item for item in changed_tools + changed_wheels if item["name"] == name)
                wheel["version"] = "0.0.1"
                with self.assertRaisesRegex(
                    ValueError, "^LibreLane wheel lock and source record disagree: " + name + "$"
                ):
                    lock.librelane_wheel_inputs(changed_tools, changed_wheels)
        tools_without_klayout = [item for item in inputs if item["name"] != "klayout-python"]
        with self.assertRaisesRegex(ValueError, "different packages"):
            lock.librelane_wheel_inputs(tools_without_klayout, wheel_inputs)
        with self.assertRaisesRegex(ValueError, "different packages"):
            lock.librelane_wheel_inputs(inputs, wheel_inputs[1:])
        with self.assertRaisesRegex(ValueError, "different packages"):
            lock.librelane_wheel_inputs(tools_without_klayout, [*wheel_inputs, klayout])

    def test_librelane_lock_preserves_base_liberty_provenance(self):
        # SHA-256 of the unmodified files in the comparison base (8f56727).
        base = {
            "env/tools.lock.json": "696cf2351646ad967265da6a6081f1fa85f86ec328dc145d75d8a0d620179db3",
            "liberty/record.json": "76aa26aaaa0171ae1a1fe55766c27f6dc7671ac02bc4a5cb78cefd08afd999a8",
        }
        for path, expected in base.items():
            with self.subTest(path=path):
                payload = (ROOT / path).read_bytes()
                self.assertEqual(hashlib.sha256(payload).hexdigest(), expected)
                self.assertNotEqual(hashlib.sha256(payload + b"\n").hexdigest(), expected)

    def test_ngspice_extraction_excludes_circuits_and_retains_build_inputs(self):
        retained = {
            "Makefile.in", "src/main.c", "tests/check/Makefile.in",
            "src/spinit.in", "tests/xspice/digital/spinit.in",
            "src/xspice/icm/analog/gain/cfunc.mod",
        }
        excluded = {
            "examples/example.cir", "examples/README", "tests/check/model.lib",
            "tests/check/input.txt", "src/test-fixture/input.txt",
            "src/unwanted.cir", "src/unwanted.sp", "src/unwanted.mod", "src/unwanted.lib",
        }
        item = {"name": "ngspice", "filename": "synthetic.tar.gz"}
        with tarfile.open(self.root / item["filename"], "w:gz") as archive:
            for name in sorted(retained | excluded):
                # These are project-authored placeholders, never real cards.
                payload = b"project extraction fixture\n"
                member = tarfile.TarInfo("ngspice-fixture/" + name)
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            source = install_tools.extract_source(item, self.root, self.root / "extracted")
        actual = {str(p.relative_to(source)) for p in source.rglob("*") if p.is_file()}
        self.assertEqual(actual, retained)
        self.assertFalse((source / "examples").exists())

    def test_unsafe_filename_and_duplicate_entry_rejected(self):
        for mutation in ("filename", "duplicate", "commit", "digest", "schema"):
            with self.subTest(mutation=mutation):
                data = copy.deepcopy(self.data)
                if mutation == "filename":
                    data["inputs"][0]["filename"] = "../escape"
                elif mutation == "duplicate":
                    data["inputs"].append(data["inputs"][0])
                elif mutation == "commit":
                    data["inputs"][1]["commit"] = "0" * 40
                elif mutation == "digest":
                    data["inputs"][0]["sha256"] = "missing"
                else:
                    data["schema_version"] = 2
                path = self.root / "invalid.lock.json"
                write_json(path, data)
                with self.assertRaises(ValueError):
                    lock.load_lock(path)

    def test_rpm_signature_must_actually_be_verified(self):
        pins = {i["name"]: i for i in self.data["inputs"]}
        for response, accepted in (("digests signatures OK", True), ("digests OK NOKEY", False)):
            with self.subTest(response=response):
                scratch = self.root / ("good" if accepted else "bad")
                scratch.mkdir()
                with mock.patch.object(install_tools, "run", return_value=mock.Mock(stdout=response)) as rpm:
                    with mock.patch("sys.stdout", new_callable=io.StringIO):
                        if accepted:
                            install_tools.check_rpm(self.root, pins, scratch)
                        else:
                            with self.assertRaisesRegex(ValueError, "signature"):
                                install_tools.check_rpm(self.root, pins, scratch)
                commands = [call.args[0] for call in rpm.call_args_list]
                leader = ["setpriv", "--no-new-privs", "--", "rpm", "--dbpath", scratch / "rpmdb"]
                self.assertEqual(commands, [
                    leader + ["--initdb"],
                    leader + ["--import", self.root / pins["klayout-key"]["filename"]],
                    leader + ["--checksig", self.root / pins["klayout"]["filename"]],
                ])

    def test_rpm_command_failures_are_not_accepted(self):
        pins = {i["name"]: i for i in self.data["inputs"]}
        for failed_step in range(3):
            with self.subTest(failed_step=failed_step):
                scratch = self.root / str(failed_step)
                scratch.mkdir()
                results = [mock.Mock(stdout="")] * failed_step
                results.append(subprocess.CalledProcessError(1, "rpm"))
                with mock.patch.object(install_tools, "run", side_effect=results):
                    with self.assertRaises(subprocess.CalledProcessError):
                        install_tools.check_rpm(self.root, pins, scratch)

    def test_container_uses_same_installer_and_locked_base(self):
        contents = (ENV / "Containerfile").read_text()
        base = next(i for i in self.data["inputs"] if i["name"] == "almalinux")
        first_instruction = next(line for line in contents.splitlines()
                                 if line.strip() and not line.lstrip().startswith("#"))
        self.assertEqual(first_instruction, "FROM " + base["image"])
        self.assertIn('install-tools.sh --prefix "$TOOLS_PREFIX" --cache', contents)
        self.assertIn("install-tools.sh --system-packages", contents)
        self.assertIn("--digital required --clean-build", contents)
        self.assertIn("COPY sources /opt/zpdk45/sources", contents)
        self.assertNotIn("./configure", contents)
        self.assertNotIn("pip install", contents)

    def test_installer_cleans_only_its_scratch_after_success_when_requested(self):
        for clean, fail in ((False, False), (True, False), (True, True)):
            with self.subTest(clean=clean, fail=fail):
                build = self.root / (str(clean) + str(fail))
                prefix = build / "tools-custom"
                prefix.mkdir(parents=True)
                marker = prefix / "keep"
                marker.write_text("installed prefix")
                unrelated = build / "tools-other-build"
                unrelated.mkdir()
                argv = ["install_tools.py", "--prefix", str(prefix), "--cache", str(self.root / "cache")]
                if clean:
                    argv.append("--clean-build")

                def run(command, **kwargs):
                    if str(ENV / "check_tools.py") in [str(arg) for arg in command]:
                        install_wheels.assert_called_once_with(
                            self.root / "cache",
                            lock.librelane_wheel_inputs(lock.load_lock(), lock.load_lock(lock.LIBRELANE_LOCK)),
                            prefix,
                        )
                        if fail:
                            raise subprocess.CalledProcessError(1, "check_tools.py")
                    if "pip" in command:
                        requirements = Path(command[-1]).read_text().splitlines()
                        self.assertEqual({line.partition("==")[0] for line in requirements},
                                         {"numpy", "scipy", "klayout"})
                        install_wheels.assert_not_called()
                    return mock.Mock(stdout="3.12.15\n")

                with mock.patch.object(install_tools, "BUILD_ROOT", build), \
                     mock.patch.object(install_tools, "verify_cache"), \
                     mock.patch.object(install_tools, "check_rpm"), \
                     mock.patch.object(install_tools, "extract_source", return_value=self.root / "source"), \
                     mock.patch.object(install_tools, "install_klayout"), \
                     mock.patch.object(install_tools, "install_librelane_wheels") as install_wheels, \
                     mock.patch.object(install_tools.digital_tools, "prepare"), \
                     mock.patch.object(install_tools.digital_tools, "install"), \
                     mock.patch.object(install_tools, "run", side_effect=run), \
                     mock.patch.object(sys, "argv", argv), \
                     mock.patch.dict(os.environ), \
                     mock.patch("sys.stdout", new_callable=io.StringIO):
                    if fail:
                        with self.assertRaises(subprocess.CalledProcessError):
                            install_tools.main()
                    else:
                        install_tools.main()
                self.assertEqual(marker.read_text(), "installed prefix")
                self.assertTrue(unrelated.is_dir())
                scratch = [p for p in build.iterdir() if p not in (prefix, unrelated)]
                self.assertEqual(len(scratch), 0 if clean and not fail else 1)

    def test_tracked_candidates_have_no_machine_paths_or_private_links(self):
        # Git is not needed: cover repository text, excluding ignored outputs.
        # Prune ignored directories before traversal: parallel checks may remove
        # their temporary build directories while this scan is running.
        ignored = {"build", "logs", ".git", "__pycache__"}
        for directory, folders, files in os.walk(ROOT):
            if Path(directory) == ROOT:
                folders[:] = [name for name in folders if not name.startswith(".")]
            folders[:] = [name for name in folders if name not in ignored]
            for name in files:
                if name in ignored:
                    continue
                path = Path(directory) / name
                text = read_text_file(path)
                if text is not None:
                    self.assertFalse(private_text(text), str(path.relative_to(ROOT)))

    def test_privacy_scan_skips_binary_files_but_checks_text(self):
        path = self.root / "fixture"
        private = "/" + "home/example/private-output"
        for data in (b"\xff" + private.encode(), b"\x00" + private.encode()):
            path.write_bytes(data)
            self.assertIsNone(read_text_file(path))
        path.write_text(private)
        self.assertTrue(private_text(read_text_file(path)))

    def test_privacy_scan_detects_deliberate_private_text(self):
        self.assertFalse(private_text("build/tools is a project-relative output"))
        self.assertTrue(private_text("/" + "home/example/private-output"))
        self.assertTrue(private_text("https:" + "//github.com/example/project/issues/123"))
