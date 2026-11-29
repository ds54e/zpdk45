# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the archive and container lifecycle with a stand-in Podman."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import unittest
from unittest.mock import patch

from tests.hvt_fit_fixture import FixtureHang, assert_reaped, assert_stopped, fixture_processes, fixture_timing

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "env"))
import check_in_container as runner
from image import LOCK_LABELS

# Keep the 10 s fixture guards. The interrupted launch test took 0.249 s.
MARKER_SECONDS = 10
INTERRUPTED_EXIT_SECONDS = 10

PODMAN = r'''
import json, os, pathlib, shutil, signal, subprocess, sys, time
base = pathlib.Path(os.environ['FAKE_BASE'])
args = sys.argv[1:]

def hold_at(marker):
    pending = base / (marker + '.pending')
    pending.write_text(f'{os.getpid()} {os.getppid()}')
    pending.replace(base / marker)
    # The parent fixture interrupts the wrapper or stops its process group.
    while True:
        signal.pause()

with (base / 'calls.jsonl').open('a') as log:
    log.write(json.dumps(args) + '\n')
mode = os.environ.get('FAKE_IMAGE', 'matching')
runtime = base / 'runtime'
if args[:2] == ['image', 'inspect']:
    if os.environ.get('FAKE_SLOW_INSPECT'):
        time.sleep(float(os.environ.get('FAKE_INSPECT_DELAY', 0)))
        hold_at('inspecting-image')
    if mode == 'missing':
        sys.exit(125)
    labels = {} if mode == 'unlabelled' else json.loads(os.environ['FAKE_LABELS'])
    if mode == 'different':
        labels['org.zpdk45.tools-lock-sha256'] = '0' * 64
    if mode == 'old-tool-image':
        del labels['org.zpdk45.librelane-lock-sha256']
    config = None if mode == 'null-config' else {'Labels': labels}
    print(json.dumps([{'Id': 'sha256:test-image', 'Config': config}]))
elif args[0] == 'run':
    # Parse options until the first positional argument, like Podman. These
    # are the value-taking options exercised by this stand-in.
    index = 1
    while args[index].startswith('-'):
        option = args[index]
        if option == '--':
            index += 1
            break
        index += 2 if option in ('--name', '--workdir', '--cgroup-parent',
                                '--memory', '--user', '--network', '--pull') else 1
    image = args[index]
    (base / 'actual-image').write_text(image)
    payload = sys.stdin.buffer.read()
    (base / 'sent.tar').write_bytes(payload)
    if os.environ.get('FAKE_START_FAIL'):
        sys.exit(int(os.environ['FAKE_START_FAIL']))
    if os.environ.get('FAKE_WAIT'):
        hold_at('container-running')
    (base / 'container-running').touch()
    if image != 'sha256:test-image':
        # A local image can even forge the expected check completion record.
        runtime.mkdir()
        (runtime / '.container-check-status').write_text('0\n')
        sys.exit(0)
    runtime.mkdir()
    # Execute the real wrapper (including tar and make ordering), with a fake
    # make executable; no container engine or EDA tool is involved.
    command = args[index + 1:]
    if os.environ.get('FAKE_TRUNCATE_ARCHIVE'):
        payload = payload[:100]
    code = subprocess.run(command, input=payload, cwd=runtime).returncode
    if 'FAKE_RECORDED_STATUS' in os.environ:
        (runtime / '.container-check-status').write_text(os.environ['FAKE_RECORDED_STATUS'])
    sys.exit(int(os.environ.get('FAKE_RUNTIME_STATUS', code)))
elif args[:2] == ['container', 'inspect']:
    if not (base / 'container-running').exists():
        sys.exit(125)
    print(json.dumps([{'Image': (base / 'actual-image').read_text()}]))
elif args[0] == 'cp':
    if os.environ.get('FAKE_COPY_FAIL') and args[1].endswith('/build/checks'):
        sys.exit(125)
    prefix = os.environ['FAKE_WORKDIR'] + '/'
    source = args[1].split(':', 1)[1]
    assert source.startswith(prefix)
    source = runtime / source[len(prefix):]
    destination = pathlib.Path(args[2])
    if not source.exists():
        sys.exit(125)
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copyfile(source, destination)
elif args[0] == 'rm':
    assert args[1] == '--force'
    if os.environ.get('FAKE_TERM_DURING_REMOVE'):
        os.kill(os.getppid(), signal.SIGTERM)
    if os.environ.get('FAKE_HOLD_REMOVAL'):
        hold_at('removing-container')
    (base / 'container-running').unlink(missing_ok=True)
    if os.environ.get('FAKE_REMOVE_RACE') and not (base / 'removed-once').exists():
        # Model a container appearing after an interrupted runtime startup
        # and the initial removal. A second removal must catch it.
        (base / 'removed-once').touch()
        (base / 'container-running').touch()
else:
    raise AssertionError(args)
'''

MAKE = r'''
import hashlib, json, os, pathlib, sys
stage = sys.argv[1]
base = pathlib.Path(os.environ['FAKE_BASE'])
with (base / 'make-calls.jsonl').open('a') as log:
    log.write(json.dumps({'stage': stage, 'prefix': os.environ['TOOLS_PREFIX'],
                          'home': os.environ['HOME'], 'cwd': os.getcwd()}) + '\n')
assert not pathlib.Path('untracked.txt').exists()
assert not pathlib.Path('build/leaked.txt').exists()
assert pathlib.Path('tracked.txt').read_text() == 'current working contents\n'
assert pathlib.Path('a file with spaces.txt').read_text() == 'project fixture\n'
assert pathlib.Path('tracked-link').is_symlink()
pin, = [item for item in json.loads(pathlib.Path('env/tools.lock.json').read_text())['inputs']
        if item['name'] == 'ngspice']
cache = pathlib.Path(os.environ['TOOLS_CACHE'])
assert cache == pathlib.Path.cwd() / 'build/cache'
assert hashlib.sha256((cache / pin['filename']).read_bytes()).hexdigest() == pin['sha256']
if stage == 'pdk':
    sys.exit(int(os.environ.get('FAKE_PDK_STATUS', '0')))
assert stage == 'check'
pathlib.Path('build/checks').mkdir(parents=True)
pathlib.Path('build/checks/results.json').write_text('project check results\n')
pathlib.Path('docs/status.md').write_text('regenerated status\n')
pathlib.Path('docs/status.inputs.toml').write_text('regenerated companion\n')
pathlib.Path('docs/limits.md').write_text('regenerated limits\n')
sys.exit(int(os.environ.get('FAKE_CHECK_STATUS', '0')))
'''


def executable(path, body):
    path.write_text("#!" + sys.executable + "\n" + body)
    path.chmod(0o755)


class ContainerCheckTests(unittest.TestCase):
    def setUp(self):
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        self.base = Path(subprocess.check_output(
            ["mktemp", "-d", "--tmpdir=" + str(build), "container-test-XXXXXXXX"], text=True).strip())
        self.addCleanup(shutil.rmtree, self.base)
        self.project = self.base / "project"
        (self.project / "env").mkdir(parents=True)
        (self.project / "docs").mkdir()
        (self.project / "build").mkdir()
        for name in ("check_in_container.py", "image.py", "lock.py", "tools.lock.json",
                     "librelane.lock.json"):
            shutil.copyfile(ROOT / "env" / name, self.project / "env" / name)
        shutil.copyfile(ROOT / "Makefile", self.project / "Makefile")
        lock = self.project / "env/tools.lock.json"
        data = json.loads(lock.read_bytes())
        pin, = [item for item in data["inputs"] if item["name"] == "ngspice"]
        pin["filename"] = "fixture-ngspice.tar.gz"
        self.cache = self.project / "build/cache"
        self.cache.mkdir()
        self.archive = self.cache / pin["filename"]
        self.archive.write_bytes(b"locked test archive")
        pin["sha256"] = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        lock.write_text(json.dumps(data))
        for name in ("tracked.txt", "a file with spaces.txt", "docs/status.md",
                     "docs/status.inputs.toml", "docs/limits.md"):
            (self.project / name).write_text("project fixture\n")
        (self.project / "tracked-link").symlink_to("tracked.txt")
        (self.project / ".gitignore").write_text("build/\n")
        subprocess.run(["git", "init", "--quiet", str(self.project)], check=True)
        subprocess.run(["git", "-C", str(self.project), "add", "."], check=True)
        (self.project / "tracked.txt").write_text("current working contents\n")
        (self.project / "untracked.txt").write_text("must not be sent\n")
        (self.project / "build/leaked.txt").write_text("must not be sent\n")
        binary = self.base / "bin"
        binary.mkdir()
        executable(binary / "podman", PODMAN)
        executable(binary / "make", MAKE)
        self.lock_digests = {
            name: hashlib.sha256((self.project / name).read_bytes()).hexdigest()
            for name in LOCK_LABELS
        }
        self.environment = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"],
                                FAKE_BASE=str(self.base), FAKE_WORKDIR=runner.WORKDIR,
                                TOOLS_PREFIX="/opt/zpdk45/image-tools",
                                FAKE_LABELS=json.dumps({label: self.lock_digests[name]
                                                        for name, label in LOCK_LABELS.items()}))
        self.environment.pop("ZPDK45_PODMAN_ARGS", None)
        self.environment.pop("TOOLS_CACHE", None)

    def invoke(self, **environment):
        return subprocess.run([sys.executable, "env/check_in_container.py"], cwd=self.project,
                              env={**self.environment, **environment}, text=True,
                              capture_output=True, timeout=30)

    def calls(self):
        return [json.loads(line) for line in (self.base / "calls.jsonl").read_text().splitlines()]

    def assert_outcome(self, expected):
        self.assertEqual((self.project / "build/container/outcome").read_text(), expected + "\n")

    def assert_copied_results(self):
        output = self.project / "build/container"
        self.assertEqual((output / "checks/results.json").read_text(), "project check results\n")
        self.assertEqual((output / "status.md").read_text(), "regenerated status\n")
        self.assertEqual((output / "status.inputs.toml").read_text(), "regenerated companion\n")
        self.assertEqual((output / "limits.md").read_text(), "regenerated limits\n")

    def test_pass_arguments_archive_and_results(self):
        cache = self.base / "alternate cache"
        self.cache.rename(cache)
        result = self.invoke(TOOLS_CACHE=str(cache), ZPDK45_PODMAN_ARGS='--cgroup-parent "shared group" --memory=2g')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        run = next(call for call in calls if call[0] == "run")
        extra_index = run.index("--cgroup-parent")
        self.assertEqual(run[extra_index:extra_index + 3],
                         ["--cgroup-parent", "shared group", "--memory=2g"])
        self.assertIn("--network=none", run)
        self.assertIn("--user=65532:65532", run)
        self.assertIn("--pull=never", run)
        self.assertLess(run.index("--pull=never"), extra_index)
        self.assertLess(run.index("--network=none"), extra_index)
        self.assertIn("--interactive", run)
        self.assertEqual(run[run.index("--workdir") + 1], runner.WORKDIR)
        self.assertLess(run.index("--memory=2g"), run.index("sha256:test-image"))
        self.assertFalse(any(arg in ("-v", "--volume", "--mount", "--privileged") for arg in run))
        self.assertNotIn(str(self.project), " ".join(run))
        self.assertNotIn("--rm", run)
        self.assertEqual(calls[-1][0:2], ["rm", "--force"])
        with tarfile.open(self.base / "sent.tar") as archive:
            names = archive.getnames()
            self.assertIn("env/tools.lock.json", names)
            self.assertIn("env/librelane.lock.json", names)
            self.assertIn("a file with spaces.txt", names)
            self.assertNotIn("untracked.txt", names)
            runtime_input = "build/cache/" + self.archive.name
            self.assertEqual([name for name in names if name.startswith(("build/", ".git/"))], [runtime_input])
            self.assertEqual(archive.extractfile(runtime_input).read(), b"locked test archive")
            self.assertTrue(archive.getmember("tracked-link").issym())
        stages = [json.loads(line) for line in (self.base / "make-calls.jsonl").read_text().splitlines()]
        self.assertEqual([stage["stage"] for stage in stages], ["pdk", "check"])
        for stage in stages:
            self.assertEqual(stage["prefix"], "/opt/zpdk45/image-tools")
            self.assertEqual(stage["home"], stage["cwd"])
        self.assert_copied_results()
        self.assertEqual((self.project / "docs/status.md").read_text(), "project fixture\n")
        self.assertEqual((self.project / "docs/status.inputs.toml").read_text(), "project fixture\n")
        self.assert_outcome("pass")

    def test_missing_or_corrupt_archive_prevents_run(self):
        self.archive.unlink()
        for message in (self.archive.name, "SHA-256 mismatch"):
            with self.subTest(message=message):
                result = self.invoke()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assert_outcome("could-not-run")
                self.assertFalse((self.base / "calls.jsonl").exists())
            self.archive.write_bytes(b"damaged")

    def test_check_failure_propagates_and_results_are_copied(self):
        result = self.invoke(FAKE_CHECK_STATUS="7")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_outcome("fail")
        self.assert_copied_results()
        self.assertEqual(self.calls()[-1][0], "rm")

    @unittest.skipUnless(shutil.which('python3.9'), 'python3.9 is not available on PATH')
    def test_host_python39_can_run_the_container_bootstrap(self):
        result = subprocess.run([shutil.which('python3.9'), 'env/check_in_container.py'],
                                cwd=self.project, env=self.environment, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_outcome('pass')
        self.assertEqual([call[0] for call in self.calls()],
                         ['image', 'run', 'container', 'cp', 'cp', 'cp', 'cp', 'cp', 'rm'])
        self.assertEqual((self.project / 'build/container/status.md').read_text(),
                         'regenerated status\n')

    def test_reserved_runtime_code_from_check_is_still_a_check_exit(self):
        result = self.invoke(FAKE_CHECK_STATUS="125")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_outcome("fail")
        self.assert_copied_results()

    def test_pdk_failure_prevents_checks_and_propagates(self):
        result = self.invoke(FAKE_PDK_STATUS="9")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_outcome("fail")
        stages = (self.base / "make-calls.jsonl").read_text().splitlines()
        self.assertEqual(len(stages), 1)
        self.assertEqual(json.loads(stages[0])["stage"], "pdk")

    def test_cannot_start_is_exit_two_and_container_is_removed(self):
        for code in (125, 126, 127):
            with self.subTest(code=code):
                result = self.invoke(FAKE_START_FAIL=str(code))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assert_outcome("could-not-run")
                self.assertIn("could not start", result.stderr)
                self.assertEqual(self.calls()[-1][0], "rm")

    def test_missing_unlabelled_and_different_images_refused_before_run(self):
        for mode in ("missing", "unlabelled", "different"):
            with self.subTest(mode=mode):
                result = self.invoke(FAKE_IMAGE=mode)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assert_outcome("could-not-run")
                self.assertIn("make image", result.stderr)
                self.assertTrue(all(call[:2] == ["image", "inspect"] for call in self.calls()))

    def test_image_with_only_the_tool_lock_label_is_refused(self):
        result = self.invoke(FAKE_IMAGE="old-tool-image")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("missing or differs for env/librelane.lock.json", result.stderr)
        self.assertIn("make image", result.stderr)
        self.assert_outcome("could-not-run")
        self.assertEqual([call[:2] for call in self.calls()], [["image", "inspect"]])

    def test_labels_are_compared_to_archived_working_locks(self):
        for name in ("env/tools.lock.json", "env/librelane.lock.json"):
            with self.subTest(name=name):
                path = self.project / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                try:
                    result = self.invoke()
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("differs for " + name, result.stderr)
                    self.assert_outcome("could-not-run")
                finally:
                    path.write_bytes(original)
        self.assertEqual([call[:2] for call in self.calls()], [["image", "inspect"]] * 2)

    def test_missing_librelane_lock_is_refused_before_inspection(self):
        (self.project / "env/librelane.lock.json").unlink()
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("tracked regular lock files required: env/librelane.lock.json", result.stderr)
        self.assert_outcome("could-not-run")
        self.assertFalse((self.base / "calls.jsonl").exists())

    def test_copy_failure_cannot_pass(self):
        result = self.invoke(FAKE_COPY_FAIL="1")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("incomplete", result.stderr)
        self.assert_outcome("could-not-run")
        self.assertEqual(self.calls()[-1][0], "rm")

    def test_copy_failure_preserves_failed_check_exit(self):
        result = self.invoke(FAKE_COPY_FAIL="1", FAKE_CHECK_STATUS="7")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_outcome("fail")

    def test_invalid_extra_quoting_is_refused(self):
        result = self.invoke(ZPDK45_PODMAN_ARGS='--memory "')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.base / "calls.jsonl").exists())

    def test_make_target_propagates_failure(self):
        result = subprocess.run([shutil.which("make"), "check-in-container",
                                 "PYTHON=" + sys.executable], cwd=self.project,
                                env={**self.environment, "FAKE_CHECK_STATUS": "7"},
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assert_outcome("fail")
        self.assertTrue((self.project / "build/container/checks/results.json").is_file())

    def test_missing_git_metadata_fails_without_starting_container(self):
        (self.project / ".git").rename(self.project / "saved-git")
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.base / "calls.jsonl").exists())

    def test_directory_symlink_cannot_import_untracked_contents(self):
        (self.project / "docs").rename(self.base / "saved-docs")
        outside = self.base / "untracked-docs"
        outside.mkdir()
        (outside / "status.md").write_text("untracked contents\n")
        (self.project / "docs").symlink_to(outside, target_is_directory=True)
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("directory symlink", result.stderr)
        self.assertFalse((self.base / "calls.jsonl").exists())

    def test_deleted_tracked_files_are_absent_from_archive(self):
        (self.project / "docs/limits.md").unlink()
        stream = io.BytesIO()
        self.assertEqual(runner.snapshot(self.project, stream), self.lock_digests)
        with tarfile.open(fileobj=stream) as archive:
            self.assertNotIn("docs/limits.md", archive.getnames())

    def test_stray_extra_word_cannot_select_another_image(self):
        result = self.invoke(ZPDK45_PODMAN_ARGS="--cgroup-parent shared group")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("inspected tool image", result.stderr)
        self.assertEqual((self.base / "actual-image").read_text(), "group")
        self.assert_outcome("could-not-run")
        run = next(call for call in self.calls() if call[0] == "run")
        for option in ("--pull=never", "--network=none"):
            self.assertLess(run.index(option), run.index("group"))
        self.assertEqual(self.calls()[-1][0], "rm")

    def test_old_results_are_removed_before_any_refusal(self):
        for environment in ({"FAKE_IMAGE": "missing"}, {"ZPDK45_PODMAN_ARGS": '"'}):
            with self.subTest(environment=environment):
                output = self.project / "build/container"
                output.mkdir(exist_ok=True)
                (output / "status.md").write_text("old result\n")
                result = self.invoke(**environment)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse((output / "status.md").exists())
                self.assert_outcome("could-not-run")
        # Snapshot failure must also clear previous reports.
        (output / "status.md").write_text("old result\n")
        (self.project / ".git").rename(self.project / "saved-git")
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((output / "status.md").exists())
        self.assert_outcome("could-not-run")

    def test_failed_old_result_removal_invalidates_outcome_first(self):
        output = self.project / "build/container"
        output.mkdir()
        (output / "outcome").write_text("pass\n")
        (output / "status.md").write_text("old result\n")
        run = runner.run
        diagnostic = io.StringIO()
        # Inject a permission error independently of the test user's privileges.
        with patch.object(runner, "run", side_effect=lambda: run(self.project)), \
             patch.object(runner.shutil, "rmtree", side_effect=PermissionError("read-only result")), \
             patch.object(runner, "run_checks") as checks, \
             patch.object(sys, "stderr", diagnostic):
            self.assertEqual(runner.main(), 2)
        self.assertFalse((output / "outcome").exists())
        self.assertTrue((output / "status.md").exists())
        checks.assert_not_called()
        self.assertEqual(diagnostic.getvalue(), "container check: read-only result\n")

    def test_regular_file_in_place_of_old_results_is_run_error(self):
        (self.project / "build/container").write_text("old result\n")
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.base / "calls.jsonl").exists())
        self.assertNotIn("Traceback", result.stderr)

    def test_unexpected_image_metadata_is_run_error(self):
        result = self.invoke(FAKE_IMAGE="null-config")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assert_outcome("could-not-run")
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertTrue(result.stderr.startswith("container check: "))
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(all(call[:2] == ["image", "inspect"] for call in self.calls()))

    def test_runtime_exit_must_match_completion_record(self):
        result = self.invoke(FAKE_RUNTIME_STATUS="137")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("disagree", result.stderr)
        self.assert_outcome("could-not-run")
        self.assertEqual(self.calls()[-1][0], "rm")

    def test_truncated_archive_stops_before_make(self):
        self.assertTrue(runner.COMMAND.startswith("set -eu\n"))
        result = self.invoke(FAKE_TRUNCATE_ARCHIVE="1")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("could not start or finish the check command", result.stderr)
        self.assertFalse((self.base / "make-calls.jsonl").exists())
        self.assert_outcome("could-not-run")
        self.assertEqual(self.calls()[-1][0], "rm")

    def test_tracked_build_file_is_refused(self):
        subprocess.run(["git", "-C", str(self.project), "add", "--force", "build/leaked.txt"],
                       check=True)
        result = self.invoke()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("refusing non-source archive entry: build/leaked.txt", result.stderr)
        self.assertFalse((self.base / "calls.jsonl").exists())
        self.assert_outcome("could-not-run")

    def test_recorded_status_must_be_an_exit_code(self):
        # Negative values model subprocess signal exits. Values above 255
        # cannot be real OS exits, but must not be accepted from a record.
        output = self.project / "build/container"
        output.mkdir()
        for status in (-9, 256):
            with self.subTest(status=status):
                (output / ".container-check-status").write_text(f"{status}\n")

                def process(args, **kwargs):
                    if args[1] == "run":
                        return subprocess.CompletedProcess(args, status)
                    return subprocess.CompletedProcess(args, 0,
                                                       '[{"Image": "sha256:test-image"}]')

                with patch.object(runner, "snapshot", return_value=self.lock_digests), \
                     patch.object(runner, "matching_image", return_value="sha256:test-image"), \
                     patch.object(runner.subprocess, "run", side_effect=process):
                    with self.assertRaisesRegex(ValueError, "disagree"):
                        runner.run_checks(self.project, output)

    def assert_rejects_record(self, record):
        result = self.invoke(FAKE_RECORDED_STATUS=record)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assert_outcome("could-not-run")
        copied = self.project / "build/container/.container-check-status"
        self.assertEqual(copied.read_bytes(), record.encode("ascii"))
        calls = self.calls()
        run = next(call for call in calls if call[0] == "run")
        name = run[run.index("--name") + 1]
        self.assertEqual(calls[-1], ["rm", "--force", name])
        self.assertFalse((self.base / "container-running").exists())

    def test_invalid_recorded_status_is_could_not_run(self):
        self.assert_rejects_record("invalid")

    def test_recorded_status_with_digit_separator_is_could_not_run(self):
        self.assert_rejects_record("0_0\n")

    def test_recorded_status_with_sign_is_could_not_run(self):
        self.assert_rejects_record("+0\n")

    def test_recorded_status_with_leading_blank_line_is_could_not_run(self):
        self.assert_rejects_record("\n0\n")

    def test_recorded_status_missing_final_lf_is_could_not_run(self):
        self.assert_rejects_record("0")

    def test_recorded_status_with_crlf_is_could_not_run(self):
        self.assert_rejects_record("0\r\n")

    def test_recorded_status_with_leading_zero_is_could_not_run(self):
        self.assert_rejects_record("00\n")

    def test_archive_normalizes_modes_and_owners(self):
        (self.project / "tracked.txt").chmod(0o666)
        (self.project / "a file with spaces.txt").chmod(0o6751)
        stream = io.BytesIO()
        runner.snapshot(self.project, stream)
        with tarfile.open(fileobj=stream) as archive:
            self.assertEqual(archive.getmember("tracked.txt").mode, 0o644)
            self.assertEqual(archive.getmember("a file with spaces.txt").mode, 0o755)
            for member in archive.getmembers():
                self.assertEqual((member.uid, member.gid), (65532, 65532))
                self.assertEqual((member.uname, member.gname), ("", ""))

    def test_hardlinked_tracked_files_are_regular_archive_members(self):
        os.link(self.project / "tracked.txt", self.project / "tracked-hardlink")
        subprocess.run(["git", "-C", str(self.project), "add", "tracked-hardlink"], check=True)
        stream = io.BytesIO()
        runner.snapshot(self.project, stream)
        with tarfile.open(fileobj=stream) as archive:
            for name in ("tracked.txt", "tracked-hardlink"):
                self.assertTrue(archive.getmember(name).isfile())
                self.assertEqual(archive.extractfile(name).read(), b"current working contents\n")

    def test_git_environment_cannot_redirect_the_snapshot(self):
        result = self.invoke(GIT_DIR=str(self.base / "absent-git"),
                             GIT_INDEX_FILE=str(self.base / "absent-index"),
                             GIT_WORK_TREE=str(self.base / "absent-tree"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_outcome("pass")

    def wait_for_marker(self, process, marker, timeout):
        operation = f"container marker {marker}"
        with fixture_timing(operation):
            deadline = time.monotonic() + timeout
            while True:
                self.assertIsNone(process.poll(), f"container runner exited before {marker}")
                if (self.base / marker).exists():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FixtureHang(operation, timeout)
                time.sleep(min(.02, remaining))

    def interrupt_at(self, marker, *, ready_marker=None, marker_timeout=None, **environment):
        with fixture_processes("interrupted container runner") as children:
            process = subprocess.Popen([sys.executable, "env/check_in_container.py"], cwd=self.project,
                                      env={**self.environment, **environment},
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                      start_new_session=True)
            children.append(process)
            try:
                if ready_marker is not None:
                    self.wait_for_marker(process, ready_marker, MARKER_SECONDS)
                self.wait_for_marker(process, marker, MARKER_SECONDS if marker_timeout is None else marker_timeout)
                process.send_signal(signal.SIGTERM)
                operation = "interrupted container runner exit"
                with fixture_timing(operation):
                    try:
                        stdout, stderr = process.communicate(timeout=INTERRUPTED_EXIT_SECONDS)
                    except subprocess.TimeoutExpired as error:
                        raise FixtureHang(operation, INTERRUPTED_EXIT_SECONDS) from error
                self.assertEqual(process.returncode, 2, stdout + stderr)
            finally:
                process.stdout.close()
                process.stderr.close()
        self.assert_outcome("could-not-run")
        return process.pid

    def test_sigterm_during_image_inspection_does_not_start_container(self):
        pid = self.interrupt_at("inspecting-image", FAKE_SLOW_INSPECT="1")
        engine, parent = map(int, (self.base / "inspecting-image").read_text().split())
        self.assertEqual(parent, pid)
        assert_stopped(self, pid, engine)
        self.assertEqual([call[:2] for call in self.calls()], [["image", "inspect"]])
        self.assertFalse((self.base / "make-calls.jsonl").exists())

    def test_sigterm_removes_running_named_container(self):
        self.interrupt_at("container-running", FAKE_WAIT="1")
        self.assertFalse((self.base / "container-running").exists())
        self.assertEqual(self.calls()[-1][0:2], ["rm", "--force"])

    def test_sigterm_during_removal_is_ignored_and_startup_race_is_retried(self):
        self.interrupt_at("container-running", FAKE_WAIT="1", FAKE_TERM_DURING_REMOVE="1",
                          FAKE_REMOVE_RACE="1")
        self.assertFalse((self.base / "container-running").exists())
        removals = [call for call in self.calls() if call[0] == "rm"]
        self.assertEqual(len(removals), 2)
        self.assertEqual(removals[0], removals[1])

    def test_marker_watchdog_stops_wrapper_and_engine(self):
        self.assertEqual(MARKER_SECONDS, 10)
        with self.assertRaisesRegex(FixtureHang, "container marker absent hung"):
            self.interrupt_at("absent", ready_marker="inspecting-image", marker_timeout=.5,
                              FAKE_SLOW_INSPECT="1", FAKE_INSPECT_DELAY=".75")
        assert_reaped(self, *map(int, (self.base / "inspecting-image").read_text().split()))
        self.assertEqual([call[:2] for call in self.calls()], [["image", "inspect"]])
        self.assert_outcome("could-not-run")

    def test_exit_watchdog_stops_blocked_container_removal(self):
        self.assertEqual(INTERRUPTED_EXIT_SECONDS, 10)
        with (patch(__name__ + ".INTERRUPTED_EXIT_SECONDS", .5),
              self.assertRaisesRegex(FixtureHang, "interrupted container runner exit hung")):
            self.interrupt_at("container-running", FAKE_WAIT="1", FAKE_HOLD_REMOVAL="1")
        pids = {int(pid) for marker in ("container-running", "removing-container")
                for pid in (self.base / marker).read_text().split()}
        assert_reaped(self, *pids)
        self.assert_outcome("could-not-run")

    def test_early_exit_is_reported_before_the_marker_deadline(self):
        with self.assertRaisesRegex(AssertionError, "container runner exited before absent"):
            self.interrupt_at("absent", FAKE_IMAGE="missing")
        self.assertEqual([call[:2] for call in self.calls()], [["image", "inspect"]])
        self.assert_outcome("could-not-run")

    def test_main_restores_previous_signal_handler_on_every_exit(self):
        def previous_handler(signum, frame):
            self.fail("previous handler was called during the run")

        def terminate():
            signal.raise_signal(signal.SIGTERM)

        original = signal.signal(signal.SIGTERM, previous_handler)
        try:
            for effect, status in ((lambda: 0, 0), (terminate, 2),
                                   (ValueError("expected"), 2), (RuntimeError("unexpected\nerror"), 2)):
                with self.subTest(effect=effect), \
                     patch.object(runner, "run", side_effect=effect), \
                     patch.object(sys, "stderr", io.StringIO()) as diagnostic:
                    self.assertEqual(runner.main(), status)
                    self.assertIs(signal.getsignal(signal.SIGTERM), previous_handler)
                    if status:
                        self.assertEqual(len(diagnostic.getvalue().splitlines()), 1)
            with patch.object(runner, "run", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    runner.main()
            self.assertIs(signal.getsignal(signal.SIGTERM), previous_handler)
        finally:
            signal.signal(signal.SIGTERM, original)
