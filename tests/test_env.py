# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Environment checks and deliberate failures; no EDA tools or pip imports."""

import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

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

    def invoke(self, command, **kwargs):
        environment = dict(kwargs.pop("env", os.environ))
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run([str(arg) for arg in command], text=True,
                              capture_output=True, timeout=30, env=environment, **kwargs)

    def fake_prefix(self, versions=None, outputs=None, codes=None):
        prefix = self.root / "prefix"
        binary = prefix / "bin"
        binary.mkdir(parents=True, exist_ok=True)
        versions = versions or dict(python="3.12.15", numpy="2.5.4", scipy="1.18.1", klayout="0.30.7")
        executable(binary / "python", "import sys\nassert sys.argv[1:3] == ['-I', '-c']\n"
                   + "print(" + repr(json.dumps(versions)) + ")\n")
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


class VersionTests(WorkspaceTest):
    def test_all_versions_and_stderr(self):
        result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix", self.fake_prefix()])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count(" OK"), 11)

    def test_installed_xschem_documentation_and_examples_are_rejected(self):
        prefix = self.fake_prefix()
        documentation = prefix / "share" / "doc" / "xschem"
        documentation.mkdir(parents=True)
        (documentation / "example.cir").write_text("project test circuit\n")
        result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix", prefix])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("xschem documentation/examples: FAIL", result.stdout)
        shutil.rmtree(documentation)
        result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix", prefix])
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
                                      "TOOLS_LOCK=" + str(altered)], cwd=ROOT)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(name + ":", result.stdout)
                self.assertIn("FAIL", result.stdout)

    def test_version_prefix_is_not_a_match(self):
        prefix = self.fake_prefix(outputs={"ngspice": "ngspice-44.20"})
        result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix", prefix])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ngspice: 44.20", result.stdout)

    def test_missing_binary_never_falls_back_to_path(self):
        prefix = self.fake_prefix()
        (prefix / "bin" / "ngspice").rename(prefix / "bin" / "other-ngspice")
        fallback = self.root / "path"
        fallback.mkdir()
        executable(fallback / "ngspice", "print('ngspice-44.2')\n")
        environment = dict(os.environ, PATH=str(fallback) + os.pathsep + os.environ["PATH"])
        result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix", prefix], env=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ngspice: FAIL", result.stdout)

    def test_error_exit_cannot_pass_with_a_version_banner(self):
        result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix",
                              self.fake_prefix(codes={"xschem": 1})])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("xschem: FAIL", result.stdout)

    def test_unparseable_or_conflicting_output_fails(self):
        for output in ("", "KLayout version unknown", "KLayout 0.30.7\nKLayout 0.30.8\n"):
            with self.subTest(output=output):
                result = self.invoke([sys.executable, ENV / "check_tools.py", "--prefix",
                                      self.fake_prefix(outputs={"klayout": output})])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("klayout: FAIL", result.stdout)

    def test_timeout_is_failure_and_other_tools_still_checked(self):
        with mock.patch.object(check_tools, "capture", side_effect=subprocess.TimeoutExpired("test", 30)):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertFalse(check_tools.check(self.root, self.data["inputs"]))
        self.assertIn("netgen: FAIL", output.getvalue())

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


class CacheTests(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.cache = self.root / "cache"
        self.cache.mkdir()
        for item in self.data["inputs"]:
            if item["kind"] == "file":
                payload = ("test-only input: " + item["name"]).encode()
                (self.cache / item["filename"]).write_bytes(payload)
                item["sha256"] = hashlib.sha256(payload).hexdigest()
            elif item["kind"] == "image":
                item["sha256"] = oci_archive(self.cache / item["filename"])
                item["image"] = item["image"].split("@")[0] + "@sha256:" + item["sha256"]
        self.lock_path = self.root / "test.lock.json"
        write_json(self.lock_path, self.data)

    def poison(self):
        # Deliberately poison the LAST file, so validation cannot build early.
        item = [i for i in self.data["inputs"] if i["kind"] == "file"][-1]
        (self.cache / item["filename"]).write_bytes(b"corrupted cache input")

    def test_full_fetch_verifies_and_skips_without_network(self):
        fake_path = self.root / "network"
        fake_path.mkdir()
        for name in ("curl", "skopeo", "dnf"):
            executable(fake_path / name, "raise SystemExit('network command must not run')\n")
        result = self.invoke([ENV / "fetch.sh", self.cache, "--lock", self.lock_path],
                             env=dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("verified "), 20)

    def test_fetch_and_install_refuse_corruption_before_network_or_build(self):
        self.poison()
        prefix = self.root / "uncreated-prefix"
        for command in ([ENV / "fetch.sh", self.cache, "--lock", self.lock_path],
                        [ENV / "install-tools.sh", "--cache", self.cache, "--prefix", prefix,
                         "--lock", self.lock_path]):
            with self.subTest(command=command[0]):
                result = self.invoke(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("SHA-256 mismatch", result.stderr)
                self.assertFalse(prefix.exists())

    def test_missing_input_cannot_be_installed(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "file")
        (self.cache / item["filename"]).unlink()
        result = self.invoke([ENV / "install-tools.sh", "--cache", self.cache,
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
        result = self.invoke([ENV / "fetch.sh", self.cache, "--lock", self.lock_path, "--files-only"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_download_is_verified_before_it_is_cached(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "file")
        (self.cache / item["filename"]).unlink()
        fake_path = self.root / "network"
        fake_path.mkdir()
        executable(fake_path / "curl", "import pathlib, sys\n"
                   "pathlib.Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'bad download')\n")
        result = self.invoke([ENV / "fetch.sh", self.cache, "--lock", self.lock_path],
                             env=dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertFalse((self.cache / item["filename"]).exists())
        self.assertEqual(list(self.cache.glob(".fetch.*")), [])

    def test_verified_download_is_cached_and_second_fetch_skips_it(self):
        item = next(i for i in self.data["inputs"] if i["kind"] == "file")
        target = self.cache / item["filename"]
        payload = target.read_bytes()
        target.unlink()
        fake_path = self.root / "network"
        fake_path.mkdir()
        marker = self.root / "downloaded"
        executable(fake_path / "curl", "import pathlib, sys\n"
                   + "pathlib.Path(" + repr(str(marker)) + ").open('a').write('once\\n')\n"
                   + "pathlib.Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes("
                   + repr(payload) + ")\n")
        environment = dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"])
        for _ in range(2):
            result = self.invoke([ENV / "fetch.sh", self.cache, "--lock", self.lock_path], env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(target.read_bytes(), payload)
        self.assertEqual(marker.read_text(), "once\n")

    def test_make_image_rejects_bad_inputs_before_podman(self):
        self.poison()
        fake_path = self.root / "network"
        fake_path.mkdir()
        marker = self.root / "podman-invoked"
        executable(fake_path / "podman", "import pathlib\npathlib.Path(" + repr(str(marker)) + ").touch()\n")
        result = self.invoke(["make", "image", "TOOLS_CACHE=" + str(self.cache),
                              "TOOLS_LOCK=" + str(self.lock_path)], cwd=ROOT,
                             env=dict(os.environ, PATH=str(fake_path) + os.pathsep + os.environ["PATH"]))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertFalse(marker.exists())

    def test_image_context_and_prefix_are_passed_to_podman(self):
        project = self.root / "project"
        fixture_env = project / "env"
        shutil.copytree(ENV, fixture_env, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(ROOT / "Makefile", project / "Makefile")
        (project / "sources").mkdir()
        shutil.copyfile(ROOT / "sources/openroad-orfs-26Q2.json",
                        project / "sources/openroad-orfs-26Q2.json")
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
                label = command[command.index("--label") + 1]
                self.assertEqual(label, image_builder.LOCK_LABEL + "=" +
                                 hashlib.sha256(self.lock_path.read_bytes()).hexdigest())
                self.assertIn("TOOLS_PREFIX=/opt/zpdk45/custom/tools", command)
                context = Path(command[-1])
                contexts.append(context)
                self.assertEqual(json.loads((context / "env/tools.lock.json").read_text()), self.data)
                self.assertEqual((context / "Makefile").read_bytes(), (ROOT / "Makefile").read_bytes())
                expected = {i["filename"] for i in self.data["inputs"]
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
        fixture_env = self.root / "env"
        fixture_env.mkdir()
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
        result = self.invoke([ENV / "fetch.sh", self.cache, "--lock", self.lock_path],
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
    def test_lock_and_source_records_agree(self):
        for item in lock.load_lock():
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
                self.assertEqual(item["sha256"], record.get("source_sha256", record.get("sha256")))
            if "commit" in item:
                self.assertEqual(item["commit"], record["commit"])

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
                    if fail and str(ENV / "check_tools.py") in [str(arg) for arg in command]:
                        raise subprocess.CalledProcessError(1, "check_tools.py")
                    return mock.Mock(stdout="3.12.15\n")

                with mock.patch.object(install_tools, "BUILD_ROOT", build), \
                     mock.patch.object(install_tools, "verify_cache"), \
                     mock.patch.object(install_tools, "check_rpm"), \
                     mock.patch.object(install_tools, "extract_source", return_value=self.root / "source"), \
                     mock.patch.object(install_tools, "install_klayout"), \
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
