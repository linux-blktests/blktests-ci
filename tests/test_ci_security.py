#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

import asyncio
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

import yaml
from jinja2 import Environment, StrictUndefined


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / ".github/actions/kubevirt-action/registry.sh"
ENTRYPOINT = ROOT / ".github/actions/kubevirt-action/entrypoint.sh"


class KubevirtEntrypointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-kubevirt-entrypoint-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.bin_directory = self.directory / "bin"
        self.bin_directory.mkdir()
        self.log_path = self.directory / "stub-calls.jsonl"
        self.log_path.touch()
        self.configmap_path = self.directory / "created-configmap.json"
        stub = r'''import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    json.dump(sys.argv, log)
    log.write("\n")

if tool == "python3":
    if len(args) < 2 or args[0] != "/ci/credentials/client.py":
        sys.exit(99)
    operation = args[1]
    if operation == "vm_namespace" and len(args) == 2:
        print("ci-vm-test")
    elif operation == "uid" and len(args) == 2:
        print("0f0e0d0c-0b0a-4908-8706-050403020100")
    elif operation == "logs" and len(args) == 4:
        Path(args[3]).write_text("console fixture\n")
    else:
        sys.exit(99)
elif tool == "kubectl":
    if args[:3] == ["get", "configmap", "kernel-image-digests"]:
        print(json.dumps({"data": {}}))
    elif args[:2] == ["get", "vmi"]:
        print("0f0e0d0c-0b0a-4908-8706-050403020100")
    elif args[:2] == ["get", "pods"]:
        print("virt-launcher-test-abcde")
    elif args[:2] == ["create", "configmap"] and "--dry-run=client" in args:
        print(json.dumps({"apiVersion": "v1", "kind": "ConfigMap",
                          "metadata": {"name": "fixture", "labels": {}}}))
    elif args[:1] == ["create"] and "-f" in args and args[-1] == "-":
        Path(os.environ["STUB_CONFIGMAP"]).write_text(sys.stdin.read())
    elif (args[:1] == ["create"] and "vm.yml" in args
          and os.environ.get("STUB_FAIL_VM_CREATE") == "1"):
        sys.exit(1)
    elif args and args[0] in ("create", "wait", "describe", "delete"):
        pass
    else:
        sys.exit(99)
elif tool == "virtctl":
    if args[:1] == ["ssh"]:
        command = next((arg.removeprefix("--command=") for arg in args
                        if arg.startswith("--command=")), "")
        if "/vm-ready" in command:
            sys.exit(0)
        sys.exit(int(os.environ.get("STUB_VIRTCTL_EXIT", "0")))
    elif args[:1] == ["scp"]:
        pass
    else:
        sys.exit(99)
elif tool == "j2":
    Path(args[args.index("-o") + 1]).write_text("fixture\n")
elif tool == "ssh-keygen":
    Path("./identity").write_text("fixture private key\n")
    Path("./identity.pub").write_text("ssh-rsa fixture\n")
else:
    sys.exit(99)
'''
        for name in ("python3", "kubectl", "virtctl", "j2", "ssh-keygen"):
            path = self.bin_directory / name
            path.write_text(f"#!{sys.executable}\n{stub}")
            path.chmod(0o755)

        self.environment = os.environ.copy()
        self.environment.update({
            "CI_BIN_DIR": str(self.bin_directory),
            "STUB_LOG": str(self.log_path),
            "STUB_CONFIGMAP": str(self.configmap_path),
            "GITHUB_REPOSITORY": "linux-blktests/example",
            "GITHUB_JOB": "test",
            "GITHUB_RUN_ID": "42",
            "RUNNER_NAME": "runner-1",
            "HOME": str(self.directory),
            "INPUT_RUN_CMDS": "",
            "INPUT_KERNEL_VERSION": "",
            "INPUT_KERNEL_IMAGE_DIGEST": "",
            "INPUT_CONTAINER_DISK_IMAGE": "",
            "INPUT_DISTRO": "",
            "INPUT_HOST_DEVICES": "",
            "INPUT_ARCHITECTURE": "",
            "INPUT_ROOT_DEVICE": "",
            "INPUT_ROOT_FLAGS": "",
        })
        self.environment.pop("GITLAB_CI", None)
        self.environment.pop("CI_VM_NAME", None)

    def clear_log(self):
        self.log_path.write_text("")

    def run_action(self, action, *arguments, overrides=None, unset=()):
        environment = self.environment.copy()
        for name in unset:
            environment.pop(name, None)
        environment.update(overrides or {})
        result = subprocess.run(
            ["bash", str(ENTRYPOINT), action, *arguments],
            cwd=self.directory, env=environment, text=True, capture_output=True, timeout=30,
        )
        calls = [json.loads(line) for line in self.log_path.read_text().splitlines()]
        return result, calls

    @staticmethod
    def tool_calls(calls, tool):
        return [call[1:] for call in calls if Path(call[0]).name == tool]

    def expected_identity_option(self):
        return f"--identity-file={self.directory.resolve() / 'identity'}"

    def expected_vm_name(self):
        leg_hash = hashlib.sha1(b"runner-1").hexdigest()[:8]
        return f"vm-runner-linux-blktests-example-test-42-{leg_hash}"

    def test_exec_vm_uses_explicit_vm_name_and_ssh_arguments(self):
        result, calls = self.run_action(
            "exec_vm", "uname -r", overrides={"CI_VM_NAME": "vm-test-1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tool_calls(calls, "virtctl"), [[
            "ssh", "-n", "ci-vm-test", "runner@vmi/vm-test-1",
            self.expected_identity_option(), "--local-ssh-opts=-o StrictHostKeyChecking=no",
            "--command=uname -r",
        ]])

    def test_exec_vm_propagates_virtctl_status(self):
        result, _ = self.run_action(
            "exec_vm", "uname -r",
            overrides={"CI_VM_NAME": "vm-test-1", "STUB_VIRTCTL_EXIT": "7"},
        )
        self.assertEqual(result.returncode, 7)

    def test_exec_vm_allows_an_empty_command(self):
        result, calls = self.run_action("exec_vm", "", overrides={"CI_VM_NAME": "vm-test-1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tool_calls(calls, "virtctl")[0][-1], "--command=")

    def test_exec_vm_prepends_freebsd_environment(self):
        result, calls = self.run_action(
            "exec_vm", "uname -r",
            overrides={"CI_VM_NAME": "vm-test-1", "INPUT_DISTRO": "freebsd"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.tool_calls(calls, "virtctl")[0][-1],
            "--command=set -a; . /etc/ci-devices.env; set +a\nuname -r",
        )

    def test_run_ssh_cmds_creates_vm_then_runs_the_command(self):
        result, calls = self.run_action("run_ssh_cmds", overrides={"INPUT_RUN_CMDS": "echo hello"})
        self.assertEqual(result.returncode, 0, result.stderr)
        kubectl_calls = self.tool_calls(calls, "kubectl")
        virtctl_calls = self.tool_calls(calls, "virtctl")
        vm_create = ["create", "-n", "ci-vm-test", "-f", "vm.yml"]
        self.assertIn(vm_create, kubectl_calls)
        self.assertEqual(len(virtctl_calls), 2)
        self.assertIn("/vm-ready", virtctl_calls[0][-1])
        self.assertEqual(
            virtctl_calls[1],
            [
                "ssh", "-n", "ci-vm-test", f"runner@vmi/{self.expected_vm_name()}",
                self.expected_identity_option(), "--local-ssh-opts=-o StrictHostKeyChecking=no",
                "--command=echo hello",
            ],
        )
        self.assertEqual(Path(calls[-1][0]).name, "virtctl")
        vm_create_index = next(
            index for index, call in enumerate(calls) if call[1:] == vm_create
        )
        readiness_index = next(
            index for index, call in enumerate(calls)
            if Path(call[0]).name == "virtctl"
            and any("/vm-ready" in arg for arg in call if arg.startswith("--command="))
        )
        self.assertLess(vm_create_index, readiness_index)
        configmap = json.loads(self.configmap_path.read_text())
        self.assertEqual(
            configmap["metadata"]["labels"]["ci.blktests.io/runner-uid"],
            "0f0e0d0c-0b0a-4908-8706-050403020100",
        )

    def test_vm_creation_stops_on_untrusted_kernel_digest(self):
        for action in ("run_ssh_cmds", "create_vm"):
            with self.subTest(action=action):
                self.clear_log()
                result, calls = self.run_action(
                    action,
                    overrides={
                        "INPUT_KERNEL_VERSION": "linus-master",
                        "INPUT_KERNEL_IMAGE_DIGEST": "",
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("has no trusted digest", result.stderr)
                kubectl_calls = self.tool_calls(calls, "kubectl")
                self.assertNotIn(["create", "-n", "ci-vm-test", "-f", "vm.yml"], kubectl_calls)
                self.assertEqual(self.tool_calls(calls, "virtctl"), [])

    def test_run_ssh_cmds_stops_when_vm_creation_fails(self):
        result, calls = self.run_action(
            "run_ssh_cmds", overrides={"STUB_FAIL_VM_CREATE": "1"},
        )
        self.assertNotEqual(result.returncode, 0)
        kubectl_calls = self.tool_calls(calls, "kubectl")
        self.assertFalse(any(call[0] == "wait" for call in kubectl_calls))
        self.assertEqual(self.tool_calls(calls, "virtctl"), [])

    def test_create_vm_stops_after_readiness(self):
        result, calls = self.run_action("create_vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["create", "-n", "ci-vm-test", "-f", "vm.yml"],
                      self.tool_calls(calls, "kubectl"))
        virtctl_calls = self.tool_calls(calls, "virtctl")
        self.assertEqual(len(virtctl_calls), 1)
        self.assertIn("/vm-ready", virtctl_calls[-1][-1])

    def test_create_vm_runs_without_input_variables(self):
        input_variables = [name for name in self.environment if name.startswith("INPUT_")]
        result, _ = self.run_action("create_vm", unset=input_variables)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('kernel_version: ""', (self.directory / "vm-data.yaml").read_text())

    def test_copy_to_vm_preserves_source_and_destination_paths(self):
        result, calls = self.run_action(
            "copy_to_vm", "./local", "/tmp/target", overrides={"CI_VM_NAME": "vm-agent-1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tool_calls(calls, "virtctl"), [[
            "scp", "-n", "ci-vm-test", self.expected_identity_option(),
            "--local-ssh-opts=-o StrictHostKeyChecking=no", "-r",
            "./local", "runner@vmi/vm-agent-1:/tmp/target",
        ]])

    def test_copy_from_vm_preserves_source_and_destination_paths(self):
        result, calls = self.run_action(
            "copy_from_vm", "results", "out", overrides={"CI_VM_NAME": "vm-agent-1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tool_calls(calls, "virtctl"), [[
            "scp", "-n", "ci-vm-test", self.expected_identity_option(),
            "--local-ssh-opts=-o StrictHostKeyChecking=no", "-r",
            "runner@vmi/vm-agent-1:results", "out",
        ]])

    def test_extract_test_artifacts_uses_copy_from_vm(self):
        result, calls = self.run_action(
            "extract_test_artifacts_for_upload", "results", overrides={"CI_VM_NAME": "vm-agent-1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tool_calls(calls, "virtctl"), [[
            "scp", "-n", "ci-vm-test", self.expected_identity_option(),
            "--local-ssh-opts=-o StrictHostKeyChecking=no", "-r",
            "runner@vmi/vm-agent-1:/home/runner/results", "artifacts",
        ]])
        self.assertTrue((self.directory / "artifacts").is_dir())

    def test_save_vm_console_resolves_the_launcher_pod(self):
        result, calls = self.run_action(
            "save_vm_console", "out.log", overrides={"CI_VM_NAME": "vm-agent-1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        kubectl_calls = self.tool_calls(calls, "kubectl")
        self.assertEqual(kubectl_calls, [
            ["get", "vmi", "vm-agent-1", "-n", "ci-vm-test", "-o", "jsonpath={.metadata.uid}"],
            ["get", "pods", "-l", "kubevirt.io/created-by=0f0e0d0c-0b0a-4908-8706-050403020100",
             "-n", "ci-vm-test", "-o", "jsonpath={.items[0].metadata.name}"],
        ])
        self.assertIn([
            "/ci/credentials/client.py", "logs", "virt-launcher-test-abcde", "out.log",
        ], self.tool_calls(calls, "python3"))
        self.assertEqual((self.directory / "out.log").read_text(), "console fixture\n")

    def test_extract_dmesg_logs_writes_description_and_console(self):
        result, calls = self.run_action("extract_dmesg_logs", overrides={"CI_VM_NAME": "vm-agent-1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.directory / "dmesg-logs/vmi-description.log").is_file())
        self.assertEqual((self.directory / "dmesg-logs/dmesg.log").read_text(), "console fixture\n")
        self.assertTrue(any(
            call[1:4] == ["describe", "vmi", "vm-agent-1"]
            for call in calls if Path(call[0]).name == "kubectl"
        ))

    def test_argument_errors_print_usage_without_virtctl(self):
        cases = (
            ("exec_vm", ()),
            ("copy_to_vm", ("./local",)),
            ("copy_from_vm", ("", "out")),
            ("save_vm_console", ()),
        )
        for action, arguments in cases:
            with self.subTest(action=action):
                self.clear_log()
                result, calls = self.run_action(action, *arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("usage:", result.stderr)
                self.assertEqual(self.tool_calls(calls, "virtctl"), [])

    def test_ci_vm_name_override_is_validated(self):
        result, calls = self.run_action("exec_vm", "uname -r", overrides={"CI_VM_NAME": "vm-agent-1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("runner@vmi/vm-agent-1", self.tool_calls(calls, "virtctl")[0])

        for vm_name in ("Bad_Name", "a" * 64):
            with self.subTest(vm_name=vm_name):
                self.clear_log()
                result, calls = self.run_action(
                    "exec_vm", "uname -r", overrides={"CI_VM_NAME": vm_name},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "ERROR: CI_VM_NAME must be a DNS label of at most 63 characters.",
                    result.stderr,
                )
                self.assertEqual(self.tool_calls(calls, "virtctl"), [])


def render_registry_gateway(overrides=None):
    variables = yaml.safe_load((ROOT / "variables.yaml").read_text())
    variables.update(overrides or {})
    template_path = ROOT / "playbooks/roles/k8s-install-private-container-registry/templates/registry-gateway.conf.j2"
    template = Environment(undefined=StrictUndefined, trim_blocks=True).from_string(
        template_path.read_text(),
    )
    return template.render(**variables).strip()


class RegistryGatewayTemplateTests(unittest.TestCase):
    def test_default_push_rules_match_the_existing_policy(self):
        rendered = render_registry_gateway()
        rules = [line for line in rendered.splitlines() if ":/v2/" in line]
        self.assertEqual(rules, [
            '        "~^POST:/v2/linux-kernel-containerdisk/blobs/uploads/$" 1;',
            '        "~^(PATCH|PUT|DELETE):/v2/linux-kernel-containerdisk/blobs/uploads/[A-Za-z0-9_.=-]+$" 1;',
            '        "~^PUT:/v2/linux-kernel-containerdisk/manifests/[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$" 1;',
        ])
        self.assertIn('        "~^(GET|HEAD):" 1;', rendered.splitlines())

    def test_additional_repositories_are_escaped_and_deduplicated(self):
        rendered = render_registry_gateway({
            "private_registry_push_repositories": [
                "linux-kernel-containerdisk", "fixture/allowed.repo", "fixture/allowed.repo",
            ],
        })
        for rule in (
            '        "~^POST:/v2/fixture/allowed\\.repo/blobs/uploads/$" 1;',
            '        "~^(PATCH|PUT|DELETE):/v2/fixture/allowed\\.repo/blobs/uploads/[A-Za-z0-9_.=-]+$" 1;',
            '        "~^PUT:/v2/fixture/allowed\\.repo/manifests/[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$" 1;',
        ):
            with self.subTest(rule=rule):
                self.assertIn(rule, rendered.splitlines())
                self.assertEqual(rendered.splitlines().count(rule), 1)
        kernel_rules = [
            line for line in rendered.splitlines() if "linux-kernel-containerdisk" in line
        ]
        self.assertEqual(kernel_rules, [
            '        "~^POST:/v2/linux-kernel-containerdisk/blobs/uploads/$" 1;',
            '        "~^(PATCH|PUT|DELETE):/v2/linux-kernel-containerdisk/blobs/uploads/[A-Za-z0-9_.=-]+$" 1;',
            '        "~^PUT:/v2/linux-kernel-containerdisk/manifests/[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$" 1;',
        ])

    def test_repository_name_assert_matches_the_registry_policy(self):
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-private-container-registry/tasks/main.yaml").read_text(),
        )
        task = next(
            task for task in tasks
            if task.get("name") == "Check registry push repository entries" and "loop" in task
        )
        expression = next(condition for condition in task["assert"]["that"] if "match(" in condition)
        pattern = re.search(r"match\('([^']+)'\)", expression).group(1)
        for name in ("linux-kernel-containerdisk", "fixture/allowed.repo", "agent-image", "a_b"):
            with self.subTest(name=name):
                self.assertIsNotNone(re.match(pattern, name))
        for name in (
            "Upper", "a..b", "-a", "a-", "a/", "/a", "a//b", "../x", "a/../b",
            "a b", 'a"b', "a$b",
        ):
            with self.subTest(name=name):
                self.assertIsNone(re.match(pattern, name))


class ImageExtractionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-image-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.output = self.directory / "output"
        self.output.mkdir()

    def layer(self, entries, compressed=True):
        path = self.directory / ("layer.tar.gz" if compressed else "layer.tar")
        with tarfile.open(path, "w:gz" if compressed else "w") as archive:
            for name, kind, value in entries:
                member = tarfile.TarInfo(name)
                member.mode = 0o6755
                if kind == "file":
                    content = value.encode()
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
                else:
                    member.type = kind
                    member.linkname = value
                    archive.addfile(member)
        return path

    def extract(self, layer, *, prefix="boot", limit=None, script=REGISTRY):
        digest = "sha256:" + hashlib.sha256(layer.read_bytes()).hexdigest()
        (self.directory / digest.removeprefix("sha256:")).write_bytes(layer.read_bytes())
        manifest = json.dumps({
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "layers": [{
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"
                if layer.suffix == ".gz" else "application/vnd.oci.image.layer.v1.tar",
                "digest": digest,
                "size": layer.stat().st_size,
            }],
        }).encode()
        (self.directory / "manifest.json").write_bytes(manifest)
        reference = "sha256:" + hashlib.sha256(manifest).hexdigest()
        environment = os.environ.copy()
        environment["FIXTURE_DIRECTORY"] = str(self.directory)
        if limit is not None:
            environment["REGISTRY_MAX_IMAGE_BYTES"] = str(limit)
        command = r"""
set -euo pipefail
source "$1"
_registry_fetch_manifest() {
  cp "$FIXTURE_DIRECTORY/manifest.json" "$3"
  : > "$2"
  printf '200\n'
}
_registry_download_blob() {
  cp "$FIXTURE_DIRECTORY/${1##*:}" "$2"
  : > "$3"
  printf '200\n'
}
registry_extract https://registry.invalid test/image "$2" "$3" "$4"
"""
        return subprocess.run(
            ["bash", "-s", "--", str(script), reference, str(self.output), prefix],
            input=command, text=True, capture_output=True, env=environment, timeout=20,
        )

    def test_regular_files_and_directories(self):
        for compressed in (True, False):
            with self.subTest(compressed=compressed):
                layer = self.layer([
                    ("./boot", tarfile.DIRTYPE, ""),
                    ("./boot/vmlinux-test", "file", "kernel"),
                    ("./boot/sub/config", "file", "configuration"),
                    ("unselected", tarfile.SYMTYPE, "/unused"),
                ], compressed=compressed)
                result = self.extract(layer)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.output / "boot/vmlinux-test").read_text(), "kernel")
                self.assertEqual((self.output / "boot/sub/config").read_text(), "configuration")
                self.assertEqual(stat.S_IMODE((self.output / "boot/vmlinux-test").stat().st_mode), 0o644)
                self.assertFalse((self.output / "unselected").exists())

    def test_non_regular_entries_are_rejected(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE,
                     tarfile.CHRTYPE, tarfile.BLKTYPE):
            with self.subTest(kind=kind):
                layer = self.layer([
                    ("boot/regular", "file", "not published on failure"),
                    ("boot/entry", kind, str(self.directory / "fixture-only")),
                ])
                result = self.extract(layer)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.output / "boot/entry").exists())
                self.assertFalse((self.output / "boot/regular").exists())

    def test_paths_are_contained(self):
        for name in ("boot/../../outside", "/boot/entry", "boot/a/../entry",
                     "boot/.wh.entry", "boot/entry\nother"):
            with self.subTest(name=name):
                result = self.extract(self.layer([(name, "file", "fixture")]))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_existing_output_must_be_regular(self):
        outside = self.directory / "fixture-only"
        outside.write_text("unchanged")
        (self.output / "previous").symlink_to(outside)
        result = self.extract(self.layer([("boot/new", "file", "new")]))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outside.read_text(), "unchanged")

    def test_output_root_must_be_a_directory(self):
        self.output.rmdir()
        outside = self.directory / "other-directory"
        outside.mkdir()
        self.output.symlink_to(outside, target_is_directory=True)
        result = self.extract(self.layer([("boot/new", "file", "new")]))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(outside.iterdir()), [])

    def test_existing_regular_files_are_updated(self):
        boot = self.output / "boot"
        boot.mkdir()
        (boot / "unchanged").write_text("keep")
        (boot / "kernel").write_text("old")
        result = self.extract(self.layer([("boot/kernel", "file", "new")]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((boot / "kernel").read_text(), "new")
        self.assertEqual((boot / "unchanged").read_text(), "keep")

    def test_extraction_is_bounded(self):
        result = self.extract(
            self.layer([("boot/data", "file", "x" * 131072)]), limit=65536,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.output / "boot/data").exists())

    def test_manifest_and_layer_integrity(self):
        layer = self.layer([("boot/data", "file", "content")])
        script = self.directory / "registry-with-altered-download.sh"
        original = REGISTRY.read_text()
        # Modify only the fixture transport, after the requested digest is set.
        original = original.replace(
            'actual_digest=$(_registry_sha256 "$layer_file")',
            'printf altered >> "$layer_file"\n    actual_digest=$(_registry_sha256 "$layer_file")',
        )
        script.write_text(original)
        result = self.extract(layer, script=script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("layer digest mismatch", result.stderr)
        self.assertFalse((self.output / "boot/data").exists())


class ActionInputsTests(unittest.TestCase):
    def test_host_devices_selects_the_first_supported_alternative(self):
        entrypoint = (ROOT / ".github/actions/kubevirt-action/entrypoint.sh").read_text()
        start = entrypoint.index("function resolve_host_devices() {")
        end = entrypoint.index("\n}\n", start) + len("\n}\n")
        function = entrypoint[start:end]
        unset = object()

        def resolve(input_devices, offered_types=unset):
            script = (
                "set -euo pipefail\n"
                + function
                + "\nresolve_host_devices\nprintf '%s\\n' \"$host_devices\"\n"
            )
            environment = os.environ.copy()
            environment["INPUT_HOST_DEVICES"] = input_devices
            if offered_types is unset:
                environment.pop("CI_HOST_DEVICE_TYPES", None)
            else:
                environment["CI_HOST_DEVICE_TYPES"] = offered_types
            return subprocess.run(
                ["bash", "-c", script], env=environment, capture_output=True,
                text=True, timeout=10,
            )

        alternatives = "nvme-wdc-zn540,nvme-wdc-sn640 || hba-broadcom-sas34xx"
        first = resolve(alternatives, "nvme-wdc-sn640,nvme-wdc-zn540,nvme-wdc-sn840")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn(
            "Selected host devices: nvme-wdc-zn540,nvme-wdc-sn640 "
            "(offered: nvme-wdc-sn640,nvme-wdc-zn540,nvme-wdc-sn840)",
            first.stdout,
        )
        self.assertEqual(json.loads(first.stdout.splitlines()[-1]), [
            {"name": "nvme-wdc-zn540-0", "deviceName": "devices.kubevirt.io/nvme-wdc-zn540"},
            {"name": "nvme-wdc-sn640-0", "deviceName": "devices.kubevirt.io/nvme-wdc-sn640"},
        ])

        second = resolve(alternatives, "hba-broadcom-sas34xx")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout.splitlines()[-1]), [
            {"name": "hba-broadcom-sas34xx-0", "deviceName": "devices.kubevirt.io/hba-broadcom-sas34xx"},
        ])

        no_match = resolve(alternatives, "")
        self.assertNotEqual(no_match.returncode, 0)
        self.assertIn("none", no_match.stderr)
        self.assertIn(alternatives, no_match.stderr)

        missing_types = resolve(alternatives)
        self.assertNotEqual(missing_types.returncode, 0)
        self.assertIn("CI_HOST_DEVICE_TYPES", missing_types.stderr)

        explicit = resolve("nvme-wdc-zn540,nvme-wdc-sn640")
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(json.loads(explicit.stdout.splitlines()[-1]), [
            {"name": "nvme-wdc-zn540-0", "deviceName": "devices.kubevirt.io/nvme-wdc-zn540"},
            {"name": "nvme-wdc-sn640-0", "deviceName": "devices.kubevirt.io/nvme-wdc-sn640"},
        ])

        unavailable = resolve("nvme-wdc-zn540", "hba-broadcom-sas34xx")
        self.assertNotEqual(unavailable.returncode, 0)

        duplicates = resolve(
            "nvme-wdc-zn540,nvme-wdc-zn540 || hba-broadcom-sas34xx",
            "nvme-wdc-zn540",
        )
        self.assertEqual(duplicates.returncode, 0, duplicates.stderr)
        self.assertEqual(json.loads(duplicates.stdout.splitlines()[-1]), [
            {"name": "nvme-wdc-zn540-0", "deviceName": "devices.kubevirt.io/nvme-wdc-zn540"},
            {"name": "nvme-wdc-zn540-1", "deviceName": "devices.kubevirt.io/nvme-wdc-zn540"},
        ])

        empty_alternative = resolve("nvme-wdc-zn540 ||", "nvme-wdc-zn540")
        self.assertNotEqual(empty_alternative.returncode, 0)

        invalid_later_alternative = resolve(
            "nvme-wdc-zn540 || invalid_name",
            "nvme-wdc-zn540",
        )
        self.assertNotEqual(invalid_later_alternative.returncode, 0)
        self.assertIn("DNS labels", invalid_later_alternative.stderr)

    def test_prepare_nvme_devices_script_is_valid_bash(self):
        roles = (
            "k8s-install-kubevirt-actions-runner-controller",
            "k8s-install-gitlab-runner",
        )
        scripts = {}
        for role in roles:
            with self.subTest(role=role):
                tasks = yaml.safe_load(
                    (ROOT / "playbooks/roles" / role / "tasks/main.yaml").read_text(),
                )
                script = next(
                    task["kubernetes.core.k8s"]["definition"]["data"]["prepare-nvme-devices.sh"]
                    for task in tasks
                    if task.get("name") == "Install prepare-nvme-devices configMap"
                )
                self.assertIn("/sys/bus/pci/drivers/mpt3sas/0000:*", script)
                result = subprocess.run(
                    ["bash", "-n"], input=script, text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                scripts[role] = script

        wait_comment = "# mpt3sas exposes attached SCSI disks asynchronously after it binds."
        surface_comment = "# Surface zoned block devices"
        wait_blocks = [
            script[
                script.index(wait_comment):
                script.index(surface_comment, script.index(wait_comment))
            ].rstrip()
            for script in scripts.values()
        ]
        self.assertEqual(wait_blocks[0], wait_blocks[1])

    def test_artifact_input_is_passed_as_data(self):
        action = yaml.safe_load((ROOT / ".github/actions/kubevirt-action/action.yaml").read_text())
        step = next(step for step in action["runs"]["steps"] if step.get("id") == "extract_artifact")
        with tempfile.TemporaryDirectory(prefix="ci-input-test-") as temporary:
            directory = Path(temporary)
            marker = directory / "unexpected"
            captured = directory / "captured"
            entrypoint = directory / "entrypoint.sh"
            entrypoint.write_text('#!/bin/bash\nprintf "%s" "$2" > "$CAPTURED_INPUT"\n')
            entrypoint.chmod(0o755)
            value = f'output $(printf unexpected > "{marker}") "quoted"'
            command = step["run"].replace("${{ inputs.vm_artifact_upload_dir }}", value)
            environment = os.environ.copy()
            environment.update({
                "GITHUB_ACTION_PATH": str(directory),
                "INPUT_VM_ARTIFACT_UPLOAD_DIR": value,
                "CAPTURED_INPUT": str(captured),
            })
            result = subprocess.run(
                ["bash", "-c", command], env=environment, capture_output=True,
                text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured.read_text(), value)
            self.assertFalse(marker.exists())

    def test_artifact_uploads_can_be_disabled(self):
        action = yaml.safe_load((ROOT / ".github/actions/kubevirt-action/action.yaml").read_text())
        self.assertEqual(action["inputs"]["upload_artifacts"]["default"], "true")
        for step in action["runs"]["steps"]:
            if (
                step.get("uses", "").startswith("actions/upload-artifact@")
                or step.get("id") in {"extract_artifact", "extract_dmesg", "unpack"}
            ):
                with self.subTest(step=step.get("name", step.get("id"))):
                    self.assertIn("inputs.upload_artifacts != 'false'", step.get("if", ""))


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProxyPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.policy = load_module(
            "ci_proxy_policy",
            "playbooks/roles/k8s-install-mitmproxy/templates/public-egress.py",
        )
        self.policy.PRIVATE_EGRESS = []

    def server(self):
        return types.SimpleNamespace(
            server=types.SimpleNamespace(
                address=("example.invalid", 443), transport_protocol="tcp",
                sni=None, error=None,
            ),
        )

    async def resolve(self, addresses):
        data = self.server()
        answers = [(None, None, None, None, (address, 443)) for address in addresses]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", new=AsyncMock(return_value=answers)):
            await self.policy.server_connect(data)
        return data.server

    async def test_public_destination_is_pinned(self):
        server = await self.resolve(["8.8.8.8"])
        self.assertIsNone(server.error)
        self.assertEqual(server.address, ("8.8.8.8", 443))
        self.assertEqual(server.sni, "example.invalid")

    async def test_non_public_destinations_are_rejected(self):
        for address in ("127.0.0.1", "10.1.2.3", "172.17.1.1", "192.168.1.1",
                        "100.64.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1",
                        "fc00::1", "224.0.0.1"):
            with self.subTest(address=address):
                server = await self.resolve([address])
                self.assertIsNotNone(server.error)
                self.assertEqual(server.address, ("example.invalid", 443))

    async def test_mixed_dns_answers_are_rejected(self):
        self.assertIsNotNone((await self.resolve(["8.8.8.8", "10.1.2.3"])).error)

    async def test_explicit_private_service_is_narrowly_allowed(self):
        self.policy.PRIVATE_EGRESS = self.policy.private_destinations(
            '[{"cidr":"10.1.2.3/32","ports":[443]}]',
        )
        self.assertIsNone((await self.resolve(["10.1.2.3"])).error)
        self.assertFalse(self.policy.permitted("10.1.2.3", 6443))
        self.assertFalse(self.policy.permitted("10.1.2.4", 443))
        self.assertFalse(self.policy.permitted("127.0.0.1", 443))

    async def test_failed_resolution_is_rejected(self):
        data = self.server()
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", new=AsyncMock(side_effect=OSError)):
            await self.policy.server_connect(data)
        self.assertIsNotNone(data.server.error)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.publisher = load_module("ci_publisher", "ci/publish-image.py")

    def test_only_a_ready_gateway_is_used(self):
        pods = {"items": [{
            "metadata": {"name": "registry-test"},
            "spec": {"containers": [{"name": "registry"}, {"name": "gateway"}]},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }]}
        with patch.object(self.publisher.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(pods)
            self.assertEqual(self.publisher.registry_pod(["kubectl"]), "registry-test")
            pods["items"][0]["metadata"]["deletionTimestamp"] = "fixture"
            run.return_value.stdout = json.dumps(pods)
            with self.assertRaises(ValueError):
                self.publisher.registry_pod(["kubectl"])

    def test_forwarded_port_is_read_without_waiting_for_process_exit(self):
        process = subprocess.Popen(
            ["python3", "-u", "-c",
             'import time; print("Forwarding from 127.0.0.1:12345 -> 5001"); time.sleep(60)'],
            stdout=subprocess.PIPE,
        )
        try:
            self.assertEqual(self.publisher.forwarding_port(process), 12345)
        finally:
            process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def test_forwarding_failure_is_reported(self):
        process = subprocess.Popen(["python3", "-c", "pass"], stdout=subprocess.PIPE)
        try:
            with self.assertRaises(ValueError):
                self.publisher.forwarding_port(process)
        finally:
            process.wait(timeout=5)
            process.stdout.close()


@unittest.skipUnless(os.environ.get("CI_CONTAINER_TESTS") == "1", "set CI_CONTAINER_TESTS=1 for local container checks")
class RegistryGatewayTests(unittest.TestCase):
    @classmethod
    def docker(cls, *arguments, stderr=subprocess.PIPE):
        result = subprocess.run(
            ["docker", *arguments], text=True, stdout=subprocess.PIPE, stderr=stderr, timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"docker {arguments[0]} exited with {result.returncode}: {result.stderr or result.stdout}")
        return result.stdout.strip()

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="ci-registry-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.directory = Path(cls.temporary.name)
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-private-container-registry/tasks/main.yaml").read_text(),
        )
        config = next(
            task["kubernetes.core.k8s"]["definition"]["data"]["config.yml"]
            for task in tasks
            if task.get("name") == "Create ConfigMap for registry config (allow deletes)"
        )
        config_path = cls.directory / "registry.yml"
        config_path.write_text(config)
        config_path.chmod(0o644)
        cls.registry = cls.docker(
            "run", "-d", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=256m",
            "--tmpfs", "/var/lib/registry:rw,size=64m",
            "--tmpfs", "/tmp:rw,size=16m",
            "-v", f"{config_path}:/etc/docker/registry/config.yml:ro",
            "-p", "127.0.0.1::5000", "-p", "127.0.0.1::5002", "registry:2",
        )
        cls.addClassCleanup(cls.docker, "rm", "-f", cls.registry)
        gateway = cls.directory / "nginx.conf"
        gateway.write_text(render_registry_gateway({
            "private_registry_push_repositories": [
                "linux-kernel-containerdisk", "fixture/allowed.repo",
            ],
        }))
        gateway.chmod(0o644)
        image = yaml.safe_load((ROOT / "variables.yaml").read_text())["private_registry_gateway_image"]
        cls.gateway = cls.docker(
            "run", "-d", "--network", f"container:{cls.registry}",
            "--read-only", "--user=101:101", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=128m",
            "--tmpfs", "/tmp:rw,size=16m,mode=1777",
            "-v", f"{gateway}:/etc/nginx/nginx.conf:ro",
            "--entrypoint", "nginx", image, "-g", "daemon off;",
        )
        cls.addClassCleanup(cls.docker, "rm", "-f", cls.gateway)
        # CRI port-forward connects to pod loopback. Docker's -p instead targets
        # the container interface, so the fixture needs a loopback relay.
        relay = """
import selectors, socket, socketserver
class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("127.0.0.1", 5001)) as upstream:
            with selectors.DefaultSelector() as selector:
                selector.register(self.request, selectors.EVENT_READ, upstream)
                selector.register(upstream, selectors.EVENT_READ, self.request)
                while True:
                    for key, _ in selector.select():
                        data = key.fileobj.recv(65536)
                        if not data:
                            return
                        key.data.sendall(data)
class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
Server(("0.0.0.0", 5002), Relay).serve_forever()
"""
        cls.relay = cls.docker(
            "run", "-d", "--network", f"container:{cls.registry}",
            "--read-only", "--user=65534:65534", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=64m",
            "python:3.10-slim-bookworm", "python3", "-u", "-c", relay,
        )
        cls.addClassCleanup(cls.docker, "rm", "-f", cls.relay)
        details = json.loads(cls.docker("inspect", cls.registry))[0]
        cls.public_port = int(details["NetworkSettings"]["Ports"]["5000/tcp"][0]["HostPort"])
        cls.admin_port = int(details["NetworkSettings"]["Ports"]["5002/tcp"][0]["HostPort"])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                status, _, _ = cls.request("GET", "/v2/")
                if status == 200 and cls.request("GET", "/v2/", admin=True)[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        diagnostics = []
        for container in (cls.registry, cls.gateway, cls.relay):
            diagnostics.append(cls.docker("logs", "--tail", "20", container, stderr=subprocess.STDOUT))
        raise RuntimeError("local registry did not become ready\n" + "\n".join(diagnostics))

    @classmethod
    def request(cls, method, path, body=None, headers=None, admin=False):
        connection = http.client.HTTPConnection(
            "127.0.0.1", cls.admin_port if admin else cls.public_port, timeout=10,
        )
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def push(self, repository, tag, *, admin=False):
        boot = self.directory / "boot"
        boot.mkdir(exist_ok=True)
        (boot / "vmlinux-test").write_text("test fixture")
        port = self.admin_port if admin else self.public_port
        result = subprocess.run(
            ["bash", "-s", "--", str(REGISTRY), f"http://127.0.0.1:{port}",
             repository, tag, str(boot)],
            input='set -euo pipefail\nsource "$1"\nregistry_push_boot_image "$2" "$3" "$4" "$5"\n',
            text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_kernel_upload_and_pinned_read(self):
        digest = self.push("linux-kernel-containerdisk", "kernel-test")
        self.assertRegex(digest, r"^sha256:[a-f0-9]{64}$")
        path = f"/v2/linux-kernel-containerdisk/manifests/{digest}"
        status, _, body = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual("sha256:" + hashlib.sha256(body).hexdigest(), digest)
        self.assertEqual(self.request("DELETE", path)[0], 403)
        self.assertEqual(self.request("GET", path)[0], 200)

    def test_administration_is_separate(self):
        digest = self.push("infrastructure-fixture", "admin-test", admin=True)
        path = f"/v2/infrastructure-fixture/manifests/{digest}"
        self.assertEqual(self.request("GET", path)[0], 200)
        self.assertEqual(self.request("DELETE", path)[0], 403)
        self.assertEqual(self.request("POST", "/v2/infrastructure-fixture/blobs/uploads/")[0], 403)
        self.assertEqual(self.request("DELETE", path, admin=True)[0], 202)

    def test_configurable_repository_upload_succeeds(self):
        self.push("fixture/allowed.repo", "allowed-test")

    def test_dot_in_repository_rule_is_escaped(self):
        self.assertEqual(self.request("POST", "/v2/fixture/allowedXrepo/blobs/uploads/")[0], 403)

    def test_write_paths_are_normalized(self):
        paths = [
            "/v2/infrastructure-fixture/manifests/test",
            "/v2/linux-kernel-containerdisk/manifests/../../infrastructure-fixture/manifests/test",
            "/v2/linux-kernel-containerdisk/manifests/a%2f..%2f..%2f..%2finfrastructure-fixture/manifests/test",
            "/v2/linux-kernel-containerdisk/manifests/a%252f..%252f..%252fextra",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.request("PUT", path, body=b"{}")[0], 403)

    def test_publisher_uses_local_administration_connection(self):
        context = self.directory / "build"
        context.mkdir()
        (context / "Dockerfile").write_text("FROM scratch\nCOPY fixture /fixture\n")
        (context / "fixture").write_text("test data")
        binaries = self.directory / "bin"
        binaries.mkdir()
        kubectl = binaries / "kubectl"
        kubectl.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys, time\n"
            "if 'get' in sys.argv:\n"
            " print(json.dumps({'items':[{'metadata':{'name':'fixture'},"
            "'spec':{'containers':[{'name':'gateway'}]},"
            "'status':{'conditions':[{'type':'Ready','status':'True'}]}}]}))\n"
            "elif 'port-forward' in sys.argv:\n"
            " print('Forwarding from 127.0.0.1:' + os.environ['FIXTURE_ADMIN_PORT'] + ' -> 5001', flush=True)\n"
            " time.sleep(120)\n"
            "else:\n"
            " sys.exit(1)\n"
        )
        kubectl.chmod(0o755)
        environment = os.environ.copy()
        environment.update({
            "PATH": str(binaries) + os.pathsep + environment["PATH"],
            "KUBECONFIG": "/unused-test-config",
            "FIXTURE_ADMIN_PORT": str(self.admin_port),
        })
        result = subprocess.run(
            ["python3", "-B", str(ROOT / "ci/publish-image.py"),
             "publisher-fixture", "--", str(context)],
            env=environment, text=True, capture_output=True, timeout=120,
        )
        self.addCleanup(
            self.docker, "image", "rm", f"127.0.0.1:{self.admin_port}/publisher-fixture:latest",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = result.stdout.strip()
        self.assertRegex(digest, r"^sha256:[a-f0-9]{64}$")
        accept = ", ".join((
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ))
        path = f"/v2/publisher-fixture/manifests/{digest}"
        self.assertEqual(self.request("GET", path, headers={"Accept": accept})[0], 200)


if __name__ == "__main__":
    unittest.main()
