"""Contract tests for archive integrity and the read-only/confirmation boundary."""

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("hce_build", Path(__file__).resolve().parents[1] / "build.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


def add_file(archive, name, raw):
    member = tarfile.TarInfo(name)
    member.size = len(raw)
    archive.addfile(member, io.BytesIO(raw))


def fixture(path, arch="amd64", version="3.0", corrupt_layer=False,
            corrupt_config=False, whiteout=False, multiple=False, unsafe=False,
            symlinked_os_release=False):
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as archive:
        if symlinked_os_release:
            member = tarfile.TarInfo("etc/os-release")
            member.type = tarfile.SYMTYPE
            member.linkname = "../usr/lib/os-release"
            archive.addfile(member)
        else:
            add_file(archive, "etc/os-release", f'ID="hce"\nVERSION_ID="{version}"\n'.encode())
        add_file(archive, "manager", b"application")
        if unsafe:
            add_file(archive, "../escape", b"unsafe")
    layers = [layer.getvalue()]
    if whiteout:
        overlay = io.BytesIO()
        with tarfile.open(fileobj=overlay, mode="w") as archive:
            add_file(archive, "etc/.wh.os-release", b"")
        layers.append(overlay.getvalue())
    diff_ids = ["sha256:" + hashlib.sha256(raw).hexdigest() for raw in layers]
    config = {"architecture": arch, "os": "linux", "rootfs": {"type": "layers", "diff_ids": diff_ids},
              "config": {"Entrypoint": ["/manager"], "User": "65532:65532", "WorkingDir": "/"}}
    raw = json.dumps(config).encode()
    digest = hashlib.sha256(raw).hexdigest()
    name = ("0" * 64 if corrupt_config else digest) + ".json"
    manifest = {"Config": name, "RepoTags": ["old/base:tag"],
                "Layers": [f"layer-{i}/layer.tar" for i in range(len(layers))]}
    with tarfile.open(path, "w:gz") as archive:
        add_file(archive, "manifest.json", json.dumps([manifest] * (2 if multiple else 1)).encode())
        add_file(archive, name, raw)
        for index, content in enumerate(layers):
            add_file(archive, manifest["Layers"][index], content + (b"bad" if corrupt_layer else b""))
    return {"config_digest": "sha256:" + digest, "diff_ids": diff_ids}


class ArchiveContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "base.tar.gz"

    def tearDown(self):
        self.temp.cleanup()

    def test_valid_archive_checks_content_and_artifacts(self):
        expected = fixture(self.path)
        actual = build.image_archive(self.path, "amd64", expected, "3.0")
        self.assertEqual(actual["artifacts"]["manager"], hashlib.sha256(b"application").hexdigest())
        self.assertEqual(actual["config_digest"], expected["config_digest"])
        self.assertEqual(actual["hce_version"], "3.0")

    def test_wrong_architecture(self):
        fixture(self.path, arch="arm64")
        with self.assertRaisesRegex(build.BuildError, "architecture"):
            build.image_archive(self.path, "amd64", version="3.0")

    def test_original_with_symlinked_os_release(self):
        expected = fixture(self.path, symlinked_os_release=True)
        actual = build.image_archive(self.path, "amd64", expected)
        self.assertEqual(set(actual["artifacts"]), {"manager"})

    def test_wrong_hce_version(self):
        fixture(self.path, version="2.0")
        with self.assertRaisesRegex(build.BuildError, "EulerOS 3.0"):
            build.image_archive(self.path, "amd64", version="3.0")

    def test_layer_corruption(self):
        fixture(self.path, corrupt_layer=True)
        with self.assertRaisesRegex(build.BuildError, "diff_ids"):
            build.image_archive(self.path, "amd64")

    def test_config_corruption(self):
        fixture(self.path, corrupt_config=True)
        with self.assertRaisesRegex(build.BuildError, "filename"):
            build.image_archive(self.path, "amd64")

    def test_frozen_input_mismatch(self):
        fixture(self.path)
        with self.assertRaisesRegex(build.BuildError, "frozen config_digest"):
            build.image_archive(self.path, "amd64", {"config_digest": "sha256:" + "f" * 64})

    def test_deleted_os_release(self):
        fixture(self.path, whiteout=True)
        with self.assertRaisesRegex(build.BuildError, "EulerOS"):
            build.image_archive(self.path, "amd64", version="3.0")

    def test_multiple_images(self):
        fixture(self.path, multiple=True)
        with self.assertRaisesRegex(build.BuildError, "exactly one"):
            build.image_archive(self.path, "amd64")

    def test_unsafe_layer_paths(self):
        fixture(self.path, unsafe=True)
        with self.assertRaisesRegex(build.BuildError, "Unsafe"):
            build.image_archive(self.path, "amd64")

    def test_base_load_uses_unique_tag(self):
        fixture(self.path)
        destination = Path(self.temp.name) / "load.tar"
        with mock.patch.object(build, "docker") as docker:
            build.load_base(self.path, "manager-hce/base:unique", destination)
        with tarfile.open(destination) as archive:
            entry = json.load(archive.extractfile("manifest.json"))[0]
        self.assertEqual(entry["RepoTags"], ["manager-hce/base:unique"])
        build.image_archive(destination, "amd64", version="3.0")
        docker.assert_called_once_with(["image", "load", "--input", str(destination)])


class CliContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "base.tar.gz"
        self.expected = fixture(self.path)
        self.work = Path(self.temp.name) / "must-not-exist"
        self.args = ["--arch", "amd64", "--base-archive", str(self.path), "--work-dir", str(self.work)]
        self.data = {"bases": {"3.0": {"amd64": self.expected}},
                     "original_images": {"amd64": {"config_digest": "sha256:" + "a" * 64}}}

    def tearDown(self):
        self.temp.cleanup()

    def test_help_has_no_checks_or_docker_calls(self):
        with mock.patch.object(build, "verify_snapshot") as checks, mock.patch.object(build, "docker") as docker:
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
                build.main(["--help"])
        self.assertEqual(result.exception.code, 0)
        checks.assert_not_called()
        docker.assert_not_called()

    def test_check_and_dry_run_do_not_write_or_call_docker(self):
        before = {p.name: build.sha256(p) for p in self.path.parent.iterdir()}
        for mode in (["check"] + self.args, ["build"] + self.args + ["--dry-run"]):
            with mock.patch.object(build, "verify_snapshot", return_value=self.data), \
                    mock.patch.object(build, "docker") as docker, mock.patch.object(build, "build") as execute:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(build.main(mode), 0)
            docker.assert_not_called()
            execute.assert_not_called()
            self.assertFalse(self.work.exists())
        self.assertEqual({p.name: build.sha256(p) for p in self.path.parent.iterdir()}, before)

    def test_build_requires_explicit_confirmation(self):
        with mock.patch.object(build, "verify_snapshot") as checks, mock.patch.object(build, "build") as execute:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
                build.main(["build"] + self.args)
        self.assertEqual(result.exception.code, 2)
        checks.assert_not_called()
        execute.assert_not_called()

    def test_mismatched_base_stops_before_docker(self):
        fixture(self.path, arch="arm64")
        with mock.patch.object(build, "verify_snapshot", return_value=self.data), \
                mock.patch.object(build, "build") as execute:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(build.main(["build"] + self.args + ["--yes"]), 1)
        execute.assert_not_called()

    def test_yes_enters_build_after_verification(self):
        with mock.patch.object(build, "verify_snapshot", return_value=self.data), \
                mock.patch.object(build, "build", return_value={"status": "passed"}) as execute:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(build.main(["build"] + self.args + ["--yes"]), 0)
        self.assertEqual(execute.call_args.args[2]["config_digest"], self.expected["config_digest"])


class ManagerHelpContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)
        self.help = "pflag: help requested\nUsage of /manager:\n      --apps   Enable the apps controller manager.\n"

    def test_frozen_nonzero_help_exit_is_success(self):
        with mock.patch.object(build, "docker", return_value=(2, self.help)) as docker:
            result = build.verify_manager_help("original", "candidate", self.run)
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(docker.call_count, 2)
        for call in docker.call_args_list:
            self.assertEqual(call.args[0][:4], ["run", "--rm", "--network", "none"])
            self.assertFalse(call.kwargs["required"])

    def test_runtime_failure_is_rejected(self):
        with mock.patch.object(build, "docker", side_effect=[(2, self.help), (127, "missing library")]):
            with self.assertRaisesRegex(build.BuildError, "candidate"):
                build.verify_manager_help("original", "candidate", self.run)

    def test_matching_unrelated_errors_are_rejected(self):
        with mock.patch.object(build, "docker", return_value=(2, "startup failure")):
            with self.assertRaisesRegex(build.BuildError, "original"):
                build.verify_manager_help("original", "candidate", self.run)

    def test_changed_cli_is_rejected(self):
        with mock.patch.object(build, "docker", side_effect=[(2, self.help), (2, self.help + "--changed\n")]):
            with self.assertRaisesRegex(build.BuildError, "differs"):
                build.verify_manager_help("original", "candidate", self.run)

    def test_help_ignores_trailing_whitespace_only(self):
        padded = self.help.replace("\n", "   \n")
        with mock.patch.object(build, "docker", side_effect=[(2, self.help), (2, padded)]):
            self.assertEqual(build.verify_manager_help("original", "candidate", self.run)["status"], "passed")

    def test_docker_stdout_stderr_order_does_not_change_usage(self):
        reordered = self.help.replace("pflag: help requested\n", "") + "pflag: help requested\n"
        with mock.patch.object(build, "docker", side_effect=[(2, self.help), (2, reordered)]):
            self.assertEqual(build.verify_manager_help("original", "candidate", self.run)["status"], "passed")


if __name__ == "__main__":
    unittest.main()
