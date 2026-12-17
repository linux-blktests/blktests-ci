#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

import copy
import base64
from contextlib import redirect_stderr
from datetime import datetime, timezone
import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from jinja2 import Environment, StrictUndefined
import yaml


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "playbooks/roles/k8s-install-ci-workload-broker/templates"
SOURCE = "gh-runner-test"
CLIENT_SOURCE = "example-agents"
CLIENT2_SOURCE = "other-agents"
FIRST = "11111111-1111-1111-1111-111111111111"
SECOND = "22222222-2222-2222-2222-222222222222"
THIRD = "33333333-3333-3333-3333-333333333333"
FOURTH = "44444444-4444-4444-4444-444444444444"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "ci/workload-broker" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load("server")
client = load("client")


def render(name, **overrides):
    context = dict(
        ci_vm_max_instances=1, ci_workload_max_builds=1,
        ci_tools_namespace="ci-tools", ci_api_ips=["10.0.0.1"],
        mitmproxy_enabled=False, kernel_build_cpu_request="4", kernel_build_cpu_limit="8",
        kernel_build_memory_request="8Gi", kernel_build_memory_limit="16Gi",
        kernel_build_ephemeral_storage_request="16Gi", kernel_build_ephemeral_storage_limit="48Gi",
        ci_vm_configmaps={"resources": [{
            "metadata": {"name": "disable-hostdev-rom"},
            "data": {"onDefineDomain.sh": "# fixture"},
        }]},
    )
    context.update(overrides)
    template = Environment(undefined=StrictUndefined).from_string((TEMPLATES / name).read_text())
    return [item for item in yaml.safe_load_all(template.render(**context)) if item]


def dict2items_filter(mapping):
    if not isinstance(mapping, dict):
        raise TypeError("dict2items requires a mapping")
    return [{"key": key, "value": value} for key, value in mapping.items()]


class BrokerAdmissionTemplateTests(unittest.TestCase):
    def test_workload_client_label_guard_matches_namespace_changes(self):
        items = render("broker-policy.yaml.j2")
        policy = next(
            item for item in items
            if item["kind"] == "ValidatingAdmissionPolicy"
            and item["metadata"]["name"] == "ci-workload-client-label"
        )
        binding = next(
            item for item in items
            if item["kind"] == "ValidatingAdmissionPolicyBinding"
            and item["metadata"]["name"] == "ci-workload-client-label"
        )

        self.assertEqual(items[0]["metadata"]["name"], "ci-broker-boundary")
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertNotIn("matchConditions", policy["spec"])
        self.assertEqual(policy["spec"]["matchConstraints"]["resourceRules"], [{
            "apiGroups": [""],
            "apiVersions": ["v1"],
            "operations": ["CREATE", "UPDATE"],
            "resources": ["namespaces", "namespaces/status", "namespaces/finalize"],
        }])
        self.assertEqual(binding["spec"]["policyName"], "ci-workload-client-label")
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        self.assertNotIn("matchResources", binding["spec"])


class MemoryAPI(server.Kubernetes):
    """Kubernetes protocol fixture. TokenReview is the authentication authority."""

    def __init__(self):
        self.now = int(time.time())
        self.objects = {}
        self.claims = {}
        self.calls = []
        self.forbidden = set()
        self.serial = 0
        self.add({"kind": "Namespace", "metadata": {
            "name": SOURCE, "labels": {server.ACCEPTING: "true"},
        }})
        settings = {
            "identity_namespace": server.identity_namespace(SOURCE),
            "max_session_seconds": 86400,
            "resources": render("workloads.yaml.j2"),
        }
        self.add({
            "kind": "ConfigMap",
            "metadata": {"name": "ci-workload-settings", "namespace": SOURCE},
            "data": {"settings.json": json.dumps(settings)},
        })
        for uid, name in ((FIRST, "runner-a"), (SECOND, "runner-b")):
            self.add({
                "kind": "Pod",
                "metadata": {"name": name, "namespace": SOURCE, "uid": uid,
                             "creationTimestamp": self.date(self.now)},
                "spec": {"serviceAccountName": "kubevirt-actions-runner"},
            })
            self.claims[uid] = {"authenticated": True, "user": {
                "username": f"system:serviceaccount:{SOURCE}:kubevirt-actions-runner",
                "extra": {
                    "authentication.kubernetes.io/pod-uid": [uid],
                    "authentication.kubernetes.io/pod-name": [name],
                },
            }}

    def add_client(self, namespace, client_label="true", uid=THIRD, name="client-a",
                   service_account="kubevirt-actions-runner"):
        labels = {server.ACCEPTING: "true"}
        if client_label is not None:
            labels[server.CLIENT] = client_label
        self.add({"kind": "Namespace", "metadata": {"name": namespace, "labels": labels}})
        settings = {
            "identity_namespace": server.identity_namespace(namespace),
            "max_session_seconds": 86400,
            "resources": render("workloads.yaml.j2"),
        }
        self.add({
            "kind": "ConfigMap",
            "metadata": {"name": "ci-workload-settings", "namespace": namespace},
            "data": {"settings.json": json.dumps(settings)},
        })
        self.add({
            "kind": "Pod",
            "metadata": {
                "name": name, "namespace": namespace, "uid": uid,
                "creationTimestamp": self.date(self.now),
            },
            "spec": {"serviceAccountName": service_account},
        })
        self.claims[uid] = {"authenticated": True, "user": {
            "username": f"system:serviceaccount:{namespace}:{service_account}",
            "extra": {
                "authentication.kubernetes.io/pod-uid": [uid],
                "authentication.kubernetes.io/pod-name": [name],
            },
        }}
        return uid

    @staticmethod
    def date(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")

    def add(self, value):
        value = copy.deepcopy(value)
        metadata = value["metadata"]
        self.serial += 1
        metadata.setdefault("uid", "fixture-object-" + str(self.serial))
        path = server.resource_path(value["kind"], metadata.get("namespace", ""), metadata["name"])
        self.objects[path] = value
        return copy.deepcopy(value)

    def request(self, method, path, data=None):
        self.calls.append((method, path, copy.deepcopy(data)))
        if path in self.forbidden:
            raise server.APIError(403)
        if path == "/apis/authentication.k8s.io/v1/tokenreviews":
            return {"status": copy.deepcopy(self.claims.get(data["spec"]["token"], {"authenticated": False}))}
        if method == "POST" and path.endswith("/token"):
            namespace = path.split("/")[4]
            binding = data["spec"]["boundObjectRef"]
            secret = self.get("Secret", namespace, binding["name"])
            if secret["metadata"]["uid"] != binding["uid"]:
                raise server.APIError(403)
            self.get("ServiceAccount", namespace, binding["name"])
            return {"status": {
                "token": "fixture-scoped-" + binding["name"],
                "expirationTimestamp": self.date(self.now + data["spec"]["expirationSeconds"]),
            }}
        if method == "GET" and path.startswith("/api/v1/namespaces?"):
            return {"items": copy.deepcopy([
                obj for obj in self.objects.values()
                if obj["kind"] == "Namespace" and obj["metadata"].get("labels", {}).get(server.MANAGED) == "true"
            ])}
        if method == "POST":
            item_path = path + "/" + data["metadata"]["name"]
            if item_path in self.objects:
                raise server.APIError(409)
            return self.add(data)
        if path not in self.objects:
            raise server.APIError(404)
        if method == "GET":
            return copy.deepcopy(self.objects[path])
        if method == "DELETE":
            expected = data.get("preconditions", {}).get("uid")
            if expected and self.objects[path]["metadata"]["uid"] != expected:
                raise server.APIError(409)
            del self.objects[path]
            return {}
        raise AssertionError((method, path))


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.api = MemoryAPI()
        self.broker = server.Broker(self.api, lambda: self.api.now)

    def provision(self, uid=FIRST):
        return self.broker.credentials(self.broker.authenticate(uid))

    def test_independent_jobs_receive_independent_bindings(self):
        first, second = self.provision(FIRST), self.provision(SECOND)
        self.assertNotEqual(first["vm_namespace"], second["vm_namespace"])
        self.assertNotEqual(first["build_namespace"], second["build_namespace"])
        for uid, result in ((FIRST, first), (SECOND, second)):
            for key in ("vm_namespace", "build_namespace"):
                binding = self.api.get("RoleBinding", result[key], "ci-workload")
                self.assertEqual(binding["subjects"], [{
                    "kind": "ServiceAccount", "name": "ci-job-" + uid,
                    "namespace": server.identity_namespace(SOURCE),
                }])
                self.assertEqual(binding["metadata"]["namespace"], result[key])
            account = self.api.get("ServiceAccount", server.identity_namespace(SOURCE), "ci-job-" + uid)
            self.assertFalse(account["automountServiceAccountToken"])
            self.assertEqual({owner["name"] for owner in account["metadata"]["ownerReferences"]}, {
                result["vm_namespace"], result["build_namespace"],
            })
        for method, path, data in self.api.calls:
            if path.endswith("/token"):
                self.assertEqual(data["spec"]["expirationSeconds"], 600)
                self.assertEqual(data["spec"]["boundObjectRef"]["kind"], "Secret")

    def test_repeated_bootstrap_reuses_its_resources(self):
        first = self.provision()
        count = len(self.api.objects)
        self.assertEqual(first, self.provision())
        self.assertEqual(len(self.api.objects), count)

    def test_labeled_client_gets_credentials(self):
        uid = self.api.add_client("example-agents")
        result = self.broker.credentials(self.broker.authenticate(uid))
        self.assertEqual(result["vm_namespace"], "ci-vm-" + uid)
        self.assertEqual(result["build_namespace"], "ci-build-" + uid)
        self.assertTrue(result["credential"]["status"]["token"].startswith("fixture-scoped-"))

    def test_unlabeled_client_is_denied_without_reading_its_pod(self):
        namespace = "example-agents"
        uid = self.api.add_client(namespace, client_label=None)
        pod_path = server.resource_path("Pod", namespace, "client-a")
        self.api.forbidden.add(pod_path)
        before = copy.deepcopy(self.api.objects)
        self.api.calls.clear()

        with self.assertRaises(server.Denied):
            self.broker.authenticate(uid)

        self.assertFalse(any(method == "GET" and path == pod_path for method, path, _ in self.api.calls))
        self.assertEqual(self.api.objects, before)

    def test_false_client_label_is_denied(self):
        uid = self.api.add_client("example-agents", client_label="false")
        with self.assertRaises(server.Denied):
            self.broker.authenticate(uid)

    def test_reserved_namespaces_are_denied_even_when_labeled(self):
        for namespace in ("default", "kube-system", "ci-foo"):
            with self.subTest(namespace=namespace):
                api = MemoryAPI()
                uid = api.add_client(namespace)
                broker = server.Broker(api, lambda: api.now)
                api.calls.clear()

                with self.assertRaises(server.Denied):
                    broker.authenticate(uid)

                self.assertEqual(
                    [path for method, path, _ in api.calls if method == "GET"],
                    [],
                )

    def test_other_service_account_in_labeled_client_is_denied(self):
        uid = self.api.add_client("example-agents", service_account="other")
        with self.assertRaises(server.Denied):
            self.broker.authenticate(uid)
        self.assertFalse(any(
            method == "GET" and path.startswith("/api/v1/namespaces/example-agents/pods/")
            for method, path, _ in self.api.calls
        ))

    def test_runner_namespace_is_accepted_without_client_label(self):
        namespace = self.api.get("Namespace", name=SOURCE)
        self.assertNotIn(server.CLIENT, namespace["metadata"]["labels"])
        self.assertTrue(self.provision()["credential"]["status"]["token"].startswith("fixture-scoped-"))

    def test_two_clients_receive_disjoint_sessions(self):
        self.api.add_client(CLIENT_SOURCE, uid=THIRD, name="agent-a")
        self.api.add_client(CLIENT2_SOURCE, uid=FOURTH, name="agent-b")
        first = self.provision(THIRD)
        second = self.provision(FOURTH)
        self.assertNotEqual(first["vm_namespace"], second["vm_namespace"])
        self.assertNotEqual(first["build_namespace"], second["build_namespace"])
        for uid, namespace, session in (
            (THIRD, CLIENT_SOURCE, first),
            (FOURTH, CLIENT2_SOURCE, second),
        ):
            for key in ("vm_namespace", "build_namespace"):
                binding = self.api.get("RoleBinding", session[key], "ci-workload")
                self.assertEqual(binding["subjects"], [{
                    "kind": "ServiceAccount", "name": "ci-job-" + uid,
                    "namespace": server.identity_namespace(namespace),
                }])
                self.assertEqual(
                    binding["metadata"]["labels"][server.SOURCE_NAMESPACE],
                    namespace,
                )
            identity_namespace = server.identity_namespace(namespace)
            account = self.api.get("ServiceAccount", identity_namespace, "ci-job-" + uid)
            self.assertEqual(
                {owner["name"] for owner in account["metadata"]["ownerReferences"]},
                {session["vm_namespace"], session["build_namespace"]},
            )

        path = server.resource_path("Namespace", name=second["vm_namespace"])
        self.api.objects[path]["metadata"].pop("labels")
        with self.assertRaises(server.Denied):
            self.broker.credentials(self.broker.authenticate(FOURTH))

    def test_cleanup_revokes_one_client_and_keeps_the_other(self):
        self.api.add_client(CLIENT_SOURCE, uid=THIRD, name="agent-a")
        self.api.add_client(CLIENT2_SOURCE, uid=FOURTH, name="agent-b")
        first = self.provision(THIRD)
        second = self.provision(FOURTH)
        self.api.objects[
            server.resource_path("Namespace", name=CLIENT_SOURCE)
        ]["metadata"]["labels"].pop(server.CLIENT)

        self.broker.cleanup()

        for namespace in (first["vm_namespace"], first["build_namespace"]):
            with self.assertRaises(server.APIError):
                self.api.get("Namespace", name=namespace)
        first_identity = server.identity_namespace(CLIENT_SOURCE)
        for kind in ("Secret", "ServiceAccount"):
            with self.assertRaises(server.APIError):
                self.api.get(kind, first_identity, "ci-job-" + THIRD)
        for namespace in (second["vm_namespace"], second["build_namespace"]):
            self.api.get("Namespace", name=namespace)
        second_identity = server.identity_namespace(CLIENT2_SOURCE)
        for kind in ("Secret", "ServiceAccount"):
            self.api.get(kind, second_identity, "ci-job-" + FOURTH)
        with self.assertRaises(server.Denied):
            self.broker.authenticate(THIRD)
        self.broker.credentials(self.broker.authenticate(FOURTH))

    def test_client_log_query_cannot_cross_into_another_namespace(self):
        self.api.add_client(CLIENT_SOURCE, uid=THIRD, name="agent-a")
        self.api.add_client(CLIENT2_SOURCE, uid=FOURTH, name="agent-b")
        first = self.provision(THIRD)
        second = self.provision(FOURTH)
        for uid, session in ((THIRD, first), (FOURTH, second)):
            self.api.add({
                "kind": "Pod", "metadata": {
                    "name": "guest", "namespace": session["vm_namespace"],
                    "labels": {server.OWNER: uid},
                    "creationTimestamp": self.api.date(self.api.now),
                },
            })
        identity = self.broker.authenticate(THIRD)
        response = {"status": "success", "data": {"result": [{
            "stream": {}, "values": [[str(self.api.now * 1_000_000_000), "own log"]],
        }]}}
        with patch.object(
            self.broker.log_opener,
            "open",
            return_value=io.BytesIO(json.dumps(response).encode()),
        ) as opened:
            self.assertEqual(list(self.broker.logs(identity, "guest")), ["own log\n"])
            query = parse_qs(urlsplit(opened.call_args.args[0]).query)["query"][0]
            self.assertIn('namespace="' + first["vm_namespace"] + '"', query)
            self.assertNotIn(second["vm_namespace"], query)

        self.api.delete("Pod", first["vm_namespace"], "guest")
        with self.assertRaises(server.Denied):
            list(self.broker.logs(identity, "guest"))

    def test_cleanup_revokes_unlabeled_client_and_keeps_runner_session(self):
        self.provision(FIRST)
        uid = self.api.add_client("example-agents")
        self.provision(uid)
        source_path = server.resource_path("Namespace", name="example-agents")
        self.api.objects[source_path]["metadata"]["labels"].pop(server.CLIENT)
        self.api.calls.clear()

        self.broker.cleanup()

        with self.assertRaises(server.APIError):
            self.api.get("Namespace", name="ci-vm-" + uid)
        self.api.get("Namespace", name="ci-vm-" + FIRST)
        self.assertFalse(any(
            method == "GET" and path.startswith("/api/v1/namespaces/example-agents/pods/")
            for method, path, _ in self.api.calls
        ))

    def test_cleanup_revokes_unlabeled_client_without_pod_access(self):
        namespace = "example-agents"
        uid = self.api.add_client(namespace)
        self.provision(uid)
        self.api.objects[server.resource_path("Namespace", name=namespace)]["metadata"]["labels"].pop(server.CLIENT)
        pod_path = server.resource_path("Pod", namespace, "client-a")
        self.api.forbidden.add(pod_path)
        self.api.calls.clear()

        self.broker.cleanup()

        with self.assertRaises(server.APIError):
            self.api.get("Namespace", name="ci-vm-" + uid)
        self.assertFalse(any(method == "GET" and path == pod_path for method, path, _ in self.api.calls))

    def test_invalid_and_unbound_credentials_do_not_provision(self):
        count = len(self.api.objects)
        for mutate in (
            lambda status: status.update(authenticated=False),
            lambda status: status["user"].pop("extra"),
            lambda status: status["user"]["extra"].update({"authentication.kubernetes.io/pod-uid": [SECOND]}),
            lambda status: status["user"].update(username="system:serviceaccount:kube-system:kubevirt-actions-runner"),
            lambda status: status["user"].update(username="system:serviceaccount:" + server.identity_namespace(SOURCE) + ":ci-job-" + FIRST),
        ):
            with self.subTest(mutate=mutate):
                original = copy.deepcopy(self.api.claims[FIRST])
                mutate(self.api.claims[FIRST])
                with self.assertRaises(server.Denied):
                    self.provision()
                self.api.claims[FIRST] = original
        with self.assertRaises(server.Denied):
            self.broker.authenticate("not-a-valid-token")
        self.assertEqual(len(self.api.objects), count)

    def test_replaced_and_terminating_source_pods_are_rejected(self):
        path = server.resource_path("Pod", SOURCE, "runner-a")
        self.api.objects[path]["metadata"]["uid"] = SECOND
        with self.assertRaises(server.Denied):
            self.provision()
        self.api.objects[path]["metadata"]["uid"] = FIRST
        self.api.objects[path]["metadata"]["deletionTimestamp"] = self.api.date(self.api.now)
        with self.assertRaises(server.Denied):
            self.provision()

    def test_namespace_collision_is_not_adopted(self):
        self.api.add({"kind": "Namespace", "metadata": {"name": "ci-vm-" + FIRST}})
        with self.assertRaises(server.Denied):
            self.provision()
        self.assertFalse(any(path.endswith("/token") for _, path, _ in self.api.calls))

    def test_changed_policy_is_not_silently_ignored(self):
        self.provision()
        path = server.resource_path("ConfigMap", SOURCE, "ci-workload-settings")
        settings = json.loads(self.api.objects[path]["data"]["settings.json"])
        settings["max_session_seconds"] = 7200
        self.api.objects[path]["data"]["settings.json"] = json.dumps(settings)
        with self.assertRaises(server.Denied):
            self.provision()

    def test_cleanup_revokes_only_the_departed_job(self):
        self.provision(FIRST)
        self.provision(SECOND)
        self.api.delete("Pod", SOURCE, "runner-a")
        self.api.calls.clear()
        self.broker.cleanup()
        deleted = [(path, body) for method, path, body in self.api.calls if method == "DELETE"]
        self.assertIn("/secrets/ci-job-" + FIRST, deleted[0][0])
        self.assertTrue(all(FIRST in path for path, _ in deleted))
        for kind, ns, name in (
            ("Namespace", "", "ci-vm-" + FIRST),
            ("Namespace", "", "ci-build-" + FIRST),
            ("Secret", server.identity_namespace(SOURCE), "ci-job-" + FIRST),
        ):
            with self.assertRaises(server.APIError):
                self.api.get(kind, ns, name)
        self.api.get("Namespace", name="ci-vm-" + SECOND)
        for path, body in deleted:
            if path.startswith("/api/v1/namespaces/ci-vm-") or path.startswith("/api/v1/namespaces/ci-build-"):
                self.assertIn("uid", body["preconditions"])

    def test_cleanup_survives_registration_namespace_removal(self):
        self.provision()
        self.api.forbidden.add(server.resource_path("Pod", SOURCE, "runner-a"))
        self.broker.cleanup()
        self.api.get("Namespace", name="ci-vm-" + FIRST)
        self.api.delete("Namespace", name=SOURCE)
        self.broker.cleanup()
        with self.assertRaises(server.APIError):
            self.api.get("Namespace", name="ci-vm-" + FIRST)

    def test_cleanup_skips_managed_namespaces_with_invalid_source_labels(self):
        self.provision()
        namespace = self.api.get("Namespace", name="ci-vm-" + FIRST)
        namespace["metadata"]["labels"][server.SOURCE_NAMESPACE] = "bad..namespace"
        self.api.add(namespace)
        self.broker.cleanup()
        self.api.get("Namespace", name="ci-vm-" + FIRST)

    def test_expired_jobs_cannot_renew_and_are_collected(self):
        self.provision()
        self.api.now += 86401
        with self.assertRaises(server.Denied):
            self.provision()
        self.broker.cleanup()
        with self.assertRaises(server.APIError):
            self.api.get("Namespace", name="ci-vm-" + FIRST)

    def test_draining_rejects_credentials_and_collects_workloads(self):
        identity = self.broker.authenticate(FIRST)
        self.broker.credentials(identity)
        self.api.objects[server.resource_path("Namespace", name=SOURCE)]["metadata"]["labels"][server.ACCEPTING] = "false"
        with self.assertRaises(server.Denied):
            self.broker.authenticate(FIRST)
        with self.assertRaises(server.Denied):
            self.broker.credentials(identity)
        self.broker.cleanup()
        with self.assertRaises(server.APIError):
            self.api.get("Namespace", name="ci-vm-" + FIRST)

    def test_completed_source_pod_is_collected_without_waiting_for_deletion(self):
        self.provision()
        self.api.objects[server.resource_path("Pod", SOURCE, "runner-a")]["status"] = {"phase": "Succeeded"}
        with self.assertRaises(server.Denied):
            self.broker.authenticate(FIRST)
        self.broker.cleanup()
        with self.assertRaises(server.APIError):
            self.api.get("Namespace", name="ci-vm-" + FIRST)

    def test_log_query_is_scoped_to_the_authenticated_namespace(self):
        identity = self.broker.authenticate(FIRST)
        self.api.add({
            "kind": "Pod", "metadata": {
                "name": "guest", "namespace": "ci-vm-" + FIRST,
                "labels": {server.OWNER: FIRST}, "creationTimestamp": self.api.date(self.api.now),
            },
        })
        response = {"status": "success", "data": {"result": [{
            "stream": {}, "values": [[str(self.api.now * 1_000_000_000), "fixture log"]],
        }]}}
        with patch.object(self.broker.log_opener, "open", return_value=io.BytesIO(json.dumps(response).encode())) as opened:
            self.assertEqual(list(self.broker.logs(identity, "guest")), ["fixture log\n"])
            query = parse_qs(urlsplit(opened.call_args.args[0]).query)["query"][0]
            self.assertIn('namespace="ci-vm-' + FIRST + '"', query)
            self.assertIn('pod="guest"', query)
        path = server.resource_path("Pod", "ci-vm-" + FIRST, "guest")
        self.api.objects[path]["metadata"]["labels"][server.OWNER] = SECOND
        with self.assertRaises(server.Denied):
            list(self.broker.logs(identity, "guest"))


class ClientAndTransportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-broker-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.api = MemoryAPI()
        key = self.directory / "tls.key"
        certificate = self.directory / "tls.crt"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout", str(key), "-out", str(certificate),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        self.service = server.Server(("127.0.0.1", 0), server.Broker(self.api, lambda: self.api.now), context)
        quiet = patch.object(self.service, "handle_error")
        quiet.start()
        self.addCleanup(quiet.stop)
        thread = threading.Thread(target=self.service.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.service.server_close)
        self.addCleanup(self.service.shutdown)
        self.url = f"https://127.0.0.1:{self.service.server_port}"
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(
            context=ssl.create_default_context(cafile=str(certificate)),
        ))
        account = self.directory / "account"
        account.mkdir()
        (account / "token").write_text(FIRST)
        (account / "ca.crt").write_text(certificate.read_text())
        configured = patch.multiple(client, URL=self.url, CA=str(certificate), ACCOUNT=account,
                                    DIRECTORY=self.directory / "credentials")
        configured.start()
        self.addCleanup(configured.stop)

    def test_logs_reject_missing_pod_with_forbidden(self):
        request = Request(
            self.url + "/v1/logs",
            json.dumps({"pod": "missing"}).encode(),
            headers={"Authorization": "Bearer " + FIRST, "Content-Type": "application/json"},
        )
        with self.assertRaises(HTTPError) as error:
            self.opener.open(request, timeout=3)
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_bootstrap_and_exec_credentials_use_scoped_token(self):
        with patch.dict(os.environ, KUBERNETES_SERVICE_HOST="10.43.0.1"):
            client.initialize()
        config = json.loads((client.DIRECTORY / "config").read_text())
        self.assertEqual(config["contexts"][0]["context"]["namespace"], "ci-build-" + FIRST)
        token = client.session()["credential"]["status"]["token"]
        self.assertTrue(token.startswith("fixture-scoped-"))
        self.assertNotEqual(token, FIRST)
        self.assertEqual((client.DIRECTORY / "session.json").stat().st_mode & 0o777, 0o600)
        count = len(self.api.calls)
        client.session()
        self.assertEqual(len(self.api.calls), count)

    def test_client_retries_connection_refused_then_succeeds(self):
        client.DIRECTORY.mkdir()
        value = {
            "uid": FIRST,
            "vm_namespace": "ci-vm-" + FIRST,
            "build_namespace": "ci-build-" + FIRST,
            "credential": {"status": {
                "token": "fixture-secret-token",
                "expirationTimestamp": "2026-12-01T12:00:00Z",
            }},
        }
        body = json.dumps(value).encode()
        refused = URLError(ConnectionRefusedError("fixture-secret-token"))
        stderr = io.StringIO()
        with (
            patch.object(client, "request", side_effect=[refused, refused, io.BytesIO(body)]) as requested,
            patch.object(client.time, "sleep") as sleep,
            redirect_stderr(stderr),
        ):
            self.assertEqual(client.session(), value)
        self.assertEqual(requested.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1])
        self.assertEqual(stderr.getvalue().splitlines(), [
            "CI workload service request failed (URLError: ConnectionRefusedError); retrying in 0.5 s",
            "CI workload service request failed (URLError: ConnectionRefusedError); retrying in 1 s",
        ])
        self.assertNotIn("fixture-secret-token", stderr.getvalue())

    def test_client_does_not_retry_http_forbidden(self):
        error = HTTPError(self.url + "/v1/credentials", 403, "Forbidden", {}, io.BytesIO(b"secret"))
        stderr = io.StringIO()
        with patch.object(client, "request", side_effect=error) as requested:
            with redirect_stderr(stderr), self.assertRaises(HTTPError):
                client.session()
        self.assertEqual(requested.call_count, 1)
        self.assertEqual(stderr.getvalue(), "")
        error.close()

    def test_client_retries_http_503_until_deadline(self):
        client.DIRECTORY.mkdir()
        error = HTTPError(self.url + "/v1/credentials", 503, "Unavailable", {}, io.BytesIO(b"secret"))
        now = [0.0]
        clock = type("Clock", (), {
            "monotonic": staticmethod(lambda: now[0]),
            "sleep": staticmethod(lambda seconds: now.__setitem__(0, now[0] + seconds)),
        })()
        stderr = io.StringIO()
        with (
            patch.object(client, "request", side_effect=error),
            patch.object(client, "time", clock),
            patch.object(sys, "argv", ["client.py", "uid"]),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exit_error,
        ):
            client.main()
        self.assertEqual(exit_error.exception.code, 1)
        self.assertEqual(now[0], client.RETRY_SECONDS)
        self.assertIn("CI workload service request failed (HTTP 503).", stderr.getvalue())
        self.assertNotIn("secret", stderr.getvalue())
        error.close()

    def test_client_cannot_select_another_workload(self):
        request = Request(
            self.url + "/v1/credentials", json.dumps({"uid": SECOND}).encode(),
            headers={"Authorization": "Bearer " + FIRST, "Content-Type": "application/json"},
        )
        before = len(self.api.objects)
        with self.assertRaises(HTTPError) as error:
            self.opener.open(request, timeout=3)
        self.assertEqual(error.exception.code, 403)
        self.assertEqual(len(self.api.objects), before)
        error.exception.close()

    def test_slow_tls_client_does_not_block_other_connections(self):
        stalled = socket.create_connection(("127.0.0.1", self.service.server_port), timeout=3)
        try:
            with self.opener.open(self.url + "/healthz", timeout=3) as response:
                self.assertEqual(response.status, 200)
        finally:
            stalled.close()

    def test_readiness_checks_api_access(self):
        with self.assertRaises(HTTPError) as error:
            self.opener.open(self.url + "/readyz", timeout=3)
        self.assertEqual(error.exception.code, 503)
        error.exception.close()
        self.api.add({"kind": "Namespace", "metadata": {"name": "ci-system"}})
        with self.opener.open(self.url + "/readyz", timeout=3) as response:
            self.assertEqual(response.status, 200)

    def test_incomplete_log_stream_does_not_replace_artifact(self):
        destination = self.directory / "dmesg.log"
        destination.write_text("previous complete result")
        with patch.object(client, "request", return_value=io.BytesIO(b'{"line":"partial"}\n')):
            with self.assertRaises(ValueError):
                client.logs("guest", destination)
        self.assertEqual(destination.read_text(), "previous complete result")
        with patch.object(client, "request", return_value=io.BytesIO(b'{"line":"complete\\n"}\n{"complete":true}\n')):
            client.logs("guest", destination)
        self.assertEqual(destination.read_text(), "complete\n")


class DeploymentTests(unittest.TestCase):
    def test_quoted_operator_counts_render_as_numbers(self):
        quotas = [item for item in render("workloads.yaml.j2", ci_workload_max_builds="2", ci_vm_max_instances="2")
                  if item["kind"] == "ResourceQuota"]
        self.assertEqual(quotas[0]["spec"]["hard"]["count/jobs.batch"], "10")
        self.assertEqual(quotas[1]["spec"]["hard"]["count/pods"], "8")

    def rendered(self, path, proxy, **extra):
        environment = Environment(undefined=StrictUndefined)
        environment.filters["b64decode"] = lambda value: base64.b64decode(value).decode()
        environment.filters["hash"] = lambda value, algorithm: hashlib.new(algorithm, value.encode()).hexdigest()
        context = dict(
            mitmproxy_enabled=proxy, runner_set_name="test", repo_name="test",
            github_config_url="https://github.com/example", github_config_secret="fixture",
            gitlab_url="https://gitlab.example.invalid",
            ci_broker_image="registry.invalid/broker@sha256:" + "a" * 64,
            arc_runner_image="registry.invalid/runner@sha256:" + "b" * 64,
            kernel_builder_image="registry.invalid/builder@sha256:" + "c" * 64,
            kubevirt_runner_job_image="registry.invalid/gitlab@sha256:" + "d" * 64,
        )
        context.update(extra)
        template = environment.from_string((ROOT / path).read_text())
        return [item for item in yaml.safe_load_all(template.render(**context)) if item]

    def check_mounts(self, pod, volume_names):
        for container in pod.get("containers", []) + pod.get("initContainers", []):
            for mount in container.get("volumeMounts", []):
                self.assertIn(mount["name"], volume_names)

    def broker_resources(self):
        return self.rendered(
            "playbooks/roles/k8s-install-ci-workload-broker/templates/deployment.yaml.j2",
            False,
            ci_api_ips=["10.0.0.1"],
            ci_broker_tls={"resources": [{"data": {"tls.crt": "fixture certificate"}}]},
        )

    def test_broker_deployment_has_no_client_allowlist_environment(self):
        deployment = next(item for item in self.broker_resources() if item["kind"] == "Deployment")
        broker = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertNotIn("env", broker)

    def test_broker_network_policy_always_accepts_labeled_clients(self):
        policy = next(item for item in self.broker_resources() if item["kind"] == "NetworkPolicy")
        selectors = [
            source["namespaceSelector"]["matchLabels"]
            for rule in policy["spec"]["ingress"]
            for source in rule["from"]
        ]
        self.assertIn({"ci.blktests.io/workload-client": "true"}, selectors)

    def test_setup_workload_client_prompts_for_one_client(self):
        play = yaml.safe_load((ROOT / "playbooks/setup-workload-client.yaml").read_text())[0]
        prompts = {item["name"]: item for item in play["vars_prompt"]}
        self.assertEqual(set(prompts), {
            "workload_client_namespace",
            "workload_client_vm_config_from",
            "workload_client_host_devices",
            "workload_client_max_session_seconds",
        })
        self.assertEqual(prompts["workload_client_namespace"]["prompt"], "Existing namespace of the workload client")
        self.assertEqual(
            prompts["workload_client_vm_config_from"]["prompt"],
            "Runner VM namespace whose disable-hostdev-rom and prepare-nvme-devices ConfigMaps the client's VMs use",
        )
        self.assertEqual(prompts["workload_client_host_devices"]["default"], "")
        self.assertEqual(prompts["workload_client_max_session_seconds"]["default"], "")
        self.assertTrue(all(item["private"] is False for item in prompts.values()))

        tasks = play["tasks"]
        self.assertEqual(tasks[0]["include_vars"], "../variables.yaml")
        client_task = next(
            task for task in tasks
            if "ci_workload_client" in task.get("ansible.builtin.set_fact", {})
        )
        self.assertEqual(set(client_task["ansible.builtin.set_fact"]["ci_workload_client"]), {
            "namespace", "vm_config_from", "host_devices", "max_session_seconds",
        })
        parse_task = next(task for task in tasks if task.get("name") == "Parse workload client host-device JSON")
        self.assertIn("from_json", str(parse_task))
        self.assertIn("rescue", parse_task)
        includes = [
            task.get("ansible.builtin.include_role", {})
            for task in tasks
            if "ansible.builtin.include_role" in task
        ]
        self.assertIn("validate-workload-client", [item.get("tasks_from") for item in includes])
        workload = next(item for item in includes if item.get("tasks_from") == "workload-client")
        self.assertNotIn("loop", workload)
        self.assertNotIn("ci_workload_" + "clients", (ROOT / "playbooks/setup-workload-client.yaml").read_text())

    def test_single_client_validator_checks_entry_rules_without_a_list(self):
        path = ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/validate-workload-client.yaml"
        tasks = yaml.safe_load(path.read_text())
        self.assertEqual(len(tasks), 1)
        self.assertNotIn("loop", tasks[0])
        checks = tasks[0]["ansible.builtin.assert"]["that"]
        for expected in (
            "ci_workload_client is mapping",
            "ci_workload_client.namespace is string",
            "ci_workload_client.namespace != 'default'",
            "ci_workload_client.vm_config_from is string",
            "ci_workload_client.host_devices is mapping",
            "ci_workload_client.max_session_seconds is integer",
        ):
            self.assertTrue(any(expected in check for check in checks), expected)
        self.assertNotIn("ci_workload_" + "clients", path.read_text())

    def test_workload_client_requires_label_guard_before_mutations(self):
        path = ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml"
        text = path.read_text()
        tasks = yaml.safe_load(text)
        pod_security = next(
            index for index, task in enumerate(tasks)
            if task.get("name") == "Require the client namespace to enforce baseline or restricted Pod Security"
        )
        policy = next(
            index for index, task in enumerate(tasks)
            if task.get("name") == "Read the workload client label admission policy"
        )
        binding = next(
            index for index, task in enumerate(tasks)
            if task.get("name") == "Read the workload client label admission policy binding"
        )
        guard = next(
            index for index, task in enumerate(tasks)
            if task.get("name") == "Require labeled workload client admission"
        )
        self.assertLess(pod_security, policy)
        self.assertLess(policy, binding)
        self.assertLess(binding, guard)
        self.assertEqual(
            tasks[guard]["ansible.builtin.assert"]["fail_msg"],
            "The workload service on this cluster predates labeled workload clients. Run playbooks/update-ci-isolation.yaml from this checkout first.",
        )
        self.assertEqual(
            tasks[policy]["kubernetes.core.k8s_info"]["api_version"],
            "admissionregistration.k8s.io/v1",
        )
        self.assertEqual(
            tasks[binding]["kubernetes.core.k8s_info"]["kind"],
            "ValidatingAdmissionPolicyBinding",
        )
        mutations = [
            index for index, task in enumerate(tasks)
            if task.get("kubernetes.core.k8s", {}).get("state") == "present"
            or "ansible.builtin.include_role" in task
        ]
        self.assertTrue(mutations)
        self.assertTrue(all(guard < index for index in mutations))
        self.assertNotIn("CI_WORKLOAD_" + "CLIENT_NAMESPACES", text)

    def test_workload_vm_quota_contains_client_host_device_counts(self):
        quota = {
            "devices.kubevirt.io/nvme-wdc-zn540": 2,
            "devices.kubevirt.io/nvme-wdc-sn640": 0,
        }
        resources = render("workloads.yaml.j2", ci_client_host_device_quota=quota)
        quotas = {
            item["metadata"]["namespace"]: item["spec"]["hard"]
            for item in resources if item["kind"] == "ResourceQuota"
        }
        baseline = {
            item["metadata"]["namespace"]: item["spec"]["hard"]
            for item in render("workloads.yaml.j2") if item["kind"] == "ResourceQuota"
        }
        self.assertEqual(quotas["$VM_NAMESPACE"]["requests.devices.kubevirt.io/nvme-wdc-zn540"], "2")
        self.assertEqual(quotas["$VM_NAMESPACE"]["requests.devices.kubevirt.io/nvme-wdc-sn640"], "0")
        self.assertEqual(quotas["$BUILD_NAMESPACE"], baseline["$BUILD_NAMESPACE"])

    def test_vm_quota_has_no_host_device_requests_by_default(self):
        resources = render("workloads.yaml.j2")
        quota = next(
            item["spec"]["hard"] for item in resources
            if item["kind"] == "ResourceQuota" and item["metadata"]["namespace"] == "$VM_NAMESPACE"
        )
        self.assertFalse(any(key.startswith("requests.") for key in quota))

    def test_default_client_namespace_keeps_runner_labels(self):
        identity = server.identity_namespace(SOURCE)
        resources = self.rendered(
            "playbooks/roles/k8s-install-ci-workload-broker/templates/client.yaml.j2",
            False,
            ci_runner_namespace=SOURCE,
            ci_identity_namespace=identity,
            ci_workload_settings={
                "identity_namespace": identity,
                "max_session_seconds": 86400,
                "resources": render("workloads.yaml.j2"),
            },
            ci_broker_tls={"resources": [{
                "data": {"tls.crt": base64.b64encode(b"fixture certificate").decode()},
            }]},
        )
        namespace = next(
            item for item in resources
            if item["kind"] == "Namespace" and item["metadata"]["name"] == SOURCE
        )
        self.assertEqual(namespace["metadata"]["labels"], {
            "ci.blktests.io/runner-set": "true",
            "ci.blktests.io/accept-workloads": "true",
            "pod-security.kubernetes.io/enforce": "restricted",
            "pod-security.kubernetes.io/enforce-version": "latest",
        })

    def test_workload_client_host_devices_accept_largest_node_or_mapping(self):
        path = ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/validate-workload-client.yaml"
        tasks = yaml.safe_load(path.read_text())
        validation = next(task for task in tasks if task.get("name") == "Validate workload client configuration")
        expressions = [
            expression for expression in validation["ansible.builtin.assert"]["that"]
            if "host_devices" in expression
        ]
        environment = Environment(undefined=StrictUndefined)
        environment.filters["dict2items"] = dict2items_filter
        environment.tests["mapping"] = lambda value: isinstance(value, dict)
        environment.tests["string"] = lambda value: isinstance(value, str)
        environment.tests["integer"] = lambda value: isinstance(value, int) and not isinstance(value, bool)
        environment.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        compiled = [environment.compile_expression(expression) for expression in expressions]

        def valid(host_devices):
            context = {"ci_workload_client": {"host_devices": host_devices}}
            return all(expression(**context) for expression in compiled)

        self.assertTrue(valid("largest-node"))
        for value in ("auto", "largest-node-extra", ""):
            with self.subTest(host_devices=value):
                self.assertFalse(valid(value))
        self.assertFalse(valid(1))
        self.assertTrue(valid({}))
        self.assertTrue(valid({"nvme-wdc-zn540": 1}))
        self.assertFalse(valid({"nvme-wdc-zn540": -1}))

    def test_largest_node_quota_expression_uses_maximum_node_allocatable(self):
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml").read_text(),
        )
        task = next(item for item in tasks if item.get("name") == "Set quota for every permitted host device")
        expression_template = task["ansible.builtin.set_fact"]["ci_client_host_device_quota"]
        match = re.fullmatch(r"\s*\{\{\s*(.*?)\s*\}\}\s*", expression_template, re.S)
        self.assertIsNotNone(match)

        environment = Environment(undefined=StrictUndefined)
        environment.filters["dict2items"] = dict2items_filter
        environment.filters["flatten"] = lambda values: [item for group in values for item in group]
        environment.filters["combine"] = lambda original, updates: {**original, **updates}
        environment.filters["regex_replace"] = lambda value, pattern, replacement="": re.sub(
            pattern, replacement, value,
        )
        expression = environment.compile_expression(match.group(1))

        zn540 = "devices.kubevirt.io/nvme-wdc-zn540"
        sn640 = "devices.kubevirt.io/nvme-wdc-sn640"
        sn840 = "devices.kubevirt.io/nvme-wdc-sn840"
        optane = "devices.kubevirt.io/nvme-intel-optane"
        nodes = [
            {"status": {"allocatable": {zn540: "6", sn640: "1"}}},
            {"status": {"allocatable": {zn540: "5", sn840: "2"}}},
            {"status": {"allocatable": {}}},
        ]
        quota = {}
        for resource in (zn540, sn640, sn840, optane):
            quota = expression(
                ci_client_host_device_quota=quota,
                ci_workload_client={"host_devices": "largest-node"},
                ci_workload_client_nodes={"resources": nodes},
                item=resource,
            )
        self.assertEqual(quota, {zn540: 6, sn640: 1, sn840: 2, optane: 0})

        self.assertEqual(
            expression(
                ci_client_host_device_quota={},
                ci_workload_client={"host_devices": {"nvme-wdc-zn540": 3}},
                item=zn540,
            ),
            {zn540: 3},
        )

    def test_largest_node_reads_nodes_only_for_that_host_device_mode(self):
        path = ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml"
        tasks = yaml.safe_load(path.read_text())
        names = [task.get("name") for task in tasks]
        collect_index = names.index("Collect permitted KubeVirt host device resources")
        node_index = names.index("Read nodes for largest-node client host-device quota")
        node_task = tasks[node_index]
        self.assertGreater(node_index, collect_index)
        self.assertEqual(node_task["kubernetes.core.k8s_info"]["kind"], "Node")
        self.assertEqual(node_task["kubernetes.core.k8s_info"]["api_version"], "v1")

        environment = Environment(undefined=StrictUndefined)
        should_read_nodes = environment.compile_expression(node_task["when"])
        self.assertTrue(should_read_nodes(ci_workload_client={"host_devices": "largest-node"}))
        self.assertFalse(should_read_nodes(ci_workload_client={"host_devices": {"nvme-wdc-zn540": 1}}))
        self.assertFalse(should_read_nodes(ci_workload_client={"host_devices": "auto"}))

        permission_task = next(
            task for task in tasks
            if task.get("name") == "Check that requested client host devices are permitted"
        )
        loop_template = permission_task["loop"]
        match = re.fullmatch(r"\s*\{\{\s*(.*?)\s*\}\}\s*", loop_template, re.S)
        self.assertIsNotNone(match)
        environment.filters["dict2items"] = dict2items_filter
        loop_expression = environment.compile_expression(match.group(1))
        self.assertEqual(
            loop_expression(ci_workload_client={"host_devices": "largest-node"}),
            [],
        )
        self.assertEqual(
            loop_expression(ci_workload_client={"host_devices": {"nvme-wdc-zn540": 1}}),
            [{"key": "nvme-wdc-zn540", "value": 1}],
        )

    def test_agent_namespace_has_only_the_client_labels(self):
        identity = server.identity_namespace("example-agents")
        resources = self.rendered(
            "playbooks/roles/k8s-install-ci-workload-broker/templates/client.yaml.j2",
            False,
            ci_client_kind="agent",
            ci_runner_namespace="example-agents",
            ci_identity_namespace=identity,
            ci_workload_settings={
                "identity_namespace": identity,
                "max_session_seconds": 86400,
                "resources": render("workloads.yaml.j2"),
            },
            ci_broker_tls={"resources": [{
                "data": {"tls.crt": base64.b64encode(b"fixture certificate").decode()},
            }]},
        )
        namespace = next(
            item for item in resources
            if item["kind"] == "Namespace" and item["metadata"]["name"] == "example-agents"
        )
        self.assertEqual(namespace["metadata"]["labels"], {
            "ci.blktests.io/workload-client": "true",
            "ci.blktests.io/accept-workloads": "true",
        })

    def test_client_registration_skips_runner_only_tasks(self):
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/client.yaml").read_text(),
        )
        for name in (
            "Revoke legacy shared workload bindings",
            "Revoke legacy node visibility",
            "Remove legacy shared workload roles",
            "Apply the runner network policy",
        ):
            task = next(item for item in tasks if item.get("name") == name)
            self.assertIn("ci_client_kind", str(task["when"]))

    def test_workload_client_policy_uses_its_hashed_identity_namespace(self):
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml").read_text(),
        )
        task = next(item for item in tasks if item.get("name") == "Install the client workload policy")
        environment = Environment(undefined=StrictUndefined)
        environment.filters["hash"] = lambda value, algorithm: hashlib.new(
            algorithm, value.encode(),
        ).hexdigest()
        resolved = {
            key: environment.from_string(value).render(
                ci_workload_client={"namespace": "example-agents"},
            )
            for key, value in task["vars"].items()
        }
        self.assertEqual(resolved["runner_namespace"], "example-agents")
        self.assertEqual(
            resolved["runner_identity_namespace"],
            server.identity_namespace("example-agents"),
        )

    def test_workload_client_sets_mitmproxy_before_registration(self):
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml").read_text(),
        )
        mitmproxy = next(
            index for index, task in enumerate(tasks)
            if task.get("name") == "Set mitmproxy_enabled fact"
        )
        registration = next(
            index for index, task in enumerate(tasks)
            if task.get("ansible.builtin.include_role", {}).get("tasks_from") == "client"
        )
        self.assertLess(mitmproxy, registration)

    def test_workload_client_requires_kernel_builder_before_configmaps(self):
        tasks = yaml.safe_load(
            (ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml").read_text(),
        )
        cronjob = next(
            index for index, task in enumerate(tasks)
            if task.get("kubernetes.core.k8s_info", {}).get("kind") == "CronJob"
            and task["kubernetes.core.k8s_info"].get("name") == "kernel-builder"
        )
        builder_assert = next(
            index for index, task in enumerate(tasks)
            if task.get("name") == "Require the kernel builder CronJob image"
        )
        registration = next(
            index for index, task in enumerate(tasks)
            if task.get("ansible.builtin.include_role", {}).get("tasks_from") == "client"
        )
        first_configmap = next(
            index for index, task in enumerate(tasks)
            if task.get("kubernetes.core.k8s", {}).get("definition", {}).get("kind") == "ConfigMap"
        )
        self.assertLess(cronjob, builder_assert)
        self.assertLess(builder_assert, registration)
        self.assertLess(builder_assert, first_configmap)
        self.assertEqual(
            tasks[cronjob]["kubernetes.core.k8s_info"],
            {
                "api_version": "batch/v1",
                "kind": "CronJob",
                "name": "kernel-builder",
                "namespace": "gh-runner-kernel-builder",
            },
        )
        assertion = " ".join(tasks[builder_assert]["ansible.builtin.assert"]["that"])
        self.assertIn("resources | length == 1", assertion)
        self.assertIn("@sha256:[0-9a-f]{64}$", assertion)

    def test_workload_client_registration_ships_no_action_code(self):
        task_file = ROOT / "playbooks/roles/k8s-install-ci-workload-broker/tasks/workload-client.yaml"
        tasks = yaml.safe_load(task_file.read_text())
        configmaps = {}
        for task in tasks:
            definition = task.get("kubernetes.core.k8s", {}).get("definition", {})
            if definition.get("kind") == "ConfigMap":
                name = definition.get("metadata", {}).get("name")
                configmaps[name] = definition

        self.assertEqual(set(configmaps), {"vm-verbs-build"})
        self.assertEqual(
            configmaps["vm-verbs-build"]["data"],
            {"kernel-builder-image": "{{ ci_kernel_builder_image }}"},
        )
        file_lookups = re.findall(r"lookup\('file',[^)]*\)", task_file.read_text())
        for forbidden in (
            ".github/actions/",
            "kernel-builder-k8s-job/templates/",
            "vm.yaml.j2",
            "vm-init.sh.j2",
            "vm-init-freebsd.sh.j2",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertEqual([lookup for lookup in file_lookups if forbidden in lookup], [])

    def test_kernel_build_action_uses_overridden_template_and_action_paths(self):
        if not shutil.which("jq"):
            self.skipTest("jq is required for the kernel build action path test")

        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            bin_dir = temporary / "bin"
            action_dir = temporary / "kubevirt-action"
            template_dir = temporary / "templates"
            bin_dir.mkdir()
            action_dir.mkdir()
            template_dir.mkdir()

            (action_dir / "runner-identity.sh").write_text(
                "#!/bin/bash\nprintf '%s\\n' '11111111-1111-1111-1111-111111111111'\n",
            )
            (action_dir / "registry.sh").write_text("")
            for name in (
                "kernel-build-job.yaml.j2",
                "kernel-build-job.sh",
                "build-kernel.sh",
                "get-base-kernel-artifacts.sh",
            ):
                shutil.copyfile(
                    ROOT / "playbooks/roles/kernel-builder-k8s-job/templates" / name,
                    template_dir / name,
                )

            kubectl = bin_dir / "kubectl"
            kubectl.write_text(
                """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$*" >> "$KUBECTL_LOG"
case "${1:-}:${2:-}" in
  create:-f)
    if [[ ${3:-} == - ]]; then
      cat >/dev/null
    fi
    exit 0
    ;;
  create:configmap)
    : > "$FROM_FILE_LOG"
    for arg in "$@"; do
      if [[ $arg == --from-file=* ]]; then
        printf '%s\\n' "${arg#--from-file=}" >> "$FROM_FILE_LOG"
      fi
    done
    printf '%s\\n' '{"metadata":{"labels":{}}}'
    ;;
  get:job)
    if [[ " $* " == *" jsonpath="* ]]; then
      printf 'job-uid\\n'
      exit 0
    fi
    exit 1
    ;;
  *)
    exit 1
    ;;
esac
""",
            )
            j2 = bin_dir / "j2"
            j2.write_text(
                """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$1" > "$J2_TEMPLATE_LOG"
[[ $3 == -o ]]
printf '%s\\n' 'kind: Job' > "$4"
""",
            )
            python3 = bin_dir / "python3"
            python3.write_text(
                """#!/bin/bash
set -euo pipefail
[[ $1 == /ci/credentials/client.py && $2 == build_namespace ]]
printf 'ci-build-test\\n'
""",
            )
            for stub in (kubectl, j2, python3):
                stub.chmod(0o755)

            environment = os.environ.copy()
            environment.update({
                "GITHUB_ACTION_PATH": str(ROOT / ".github/actions/kernel-build-action"),
                "KERNEL_BUILD_TEMPLATES_DIR": str(template_dir),
                "KUBEVIRT_ACTION_DIR": str(action_dir),
                "KERNEL_BUILDER_IMAGE": "registry.invalid/b@sha256:" + "a" * 64,
                "GITHUB_OUTPUT": str(temporary / "github-output"),
                "INPUT_KERNEL_TREE": "https://example.invalid/kernel.git",
                "INPUT_KERNEL_REF": "test-ref",
                "KUBECTL_LOG": str(temporary / "kubectl.log"),
                "FROM_FILE_LOG": str(temporary / "from-file.log"),
                "J2_TEMPLATE_LOG": str(temporary / "j2-template.log"),
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            })
            for name in (
                "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "no_proxy",
            ):
                environment.pop(name, None)

            result = subprocess.run(
                ["bash", str(ROOT / ".github/actions/kernel-build-action/entrypoint.sh"), "build"],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=30,
            )

            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(
                "kernel build Job was replaced",
                result.stderr,
                f"stdout={result.stdout!r} stderr={result.stderr!r}",
            )
            self.assertEqual(
                (temporary / "j2-template.log").read_text().strip(),
                str(template_dir / "kernel-build-job.yaml.j2"),
            )
            self.assertEqual(
                (temporary / "from-file.log").read_text().splitlines(),
                [
                    str(template_dir / "kernel-build-job.sh"),
                    str(template_dir / "build-kernel.sh"),
                    str(template_dir / "get-base-kernel-artifacts.sh"),
                    str(action_dir / "registry.sh"),
                ],
            )
            calls = (temporary / "kubectl.log").read_text().splitlines()
            self.assertTrue(any(call.startswith("create configmap ") for call in calls))
            self.assertIn("-o json", calls[-1])
            self.assertTrue(calls[-1].startswith("get job "))
            used_paths = [
                (temporary / "j2-template.log").read_text().strip(),
                *(temporary / "from-file.log").read_text().splitlines(),
            ]
            self.assertFalse(any(path.startswith(str(ROOT / "playbooks")) for path in used_paths))

    def test_arc_runner_group_renders_without_changing_labels(self):
        values = self.rendered(
            "playbooks/roles/k8s-install-kubevirt-actions-runner-controller/templates/arc-vm-scale-set-values.yaml.j2",
            False,
            arc_runner_group="restricted",
            pci_device_labels=["nvme-wdc-zn540", "nvme-wdc-sn640"],
        )[0]
        self.assertEqual(values["runnerGroup"], "restricted")
        self.assertEqual(values["scaleSetLabels"], [
            "arc-vm-test", "nvme-wdc-zn540", "nvme-wdc-sn640",
        ])

    def test_arc_runner_group_is_omitted_when_unset(self):
        values = self.rendered(
            "playbooks/roles/k8s-install-kubevirt-actions-runner-controller/templates/arc-vm-scale-set-values.yaml.j2",
            False,
        )[0]
        self.assertNotIn("runnerGroup", values)

    def test_arc_runner_environment_reports_host_device_types(self):
        path = "playbooks/roles/k8s-install-kubevirt-actions-runner-controller/templates/arc-vm-scale-set-values.yaml.j2"
        values = self.rendered(
            path, False, pci_device_labels=["nvme-wdc-zn540", "nvme-wdc-sn640"],
        )[0]
        environment = {item["name"]: item["value"] for item in values["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(environment["CI_HOST_DEVICE_TYPES"], "nvme-wdc-zn540,nvme-wdc-sn640")

        values = self.rendered(path, False, pci_device_labels=[])[0]
        environment = {item["name"]: item["value"] for item in values["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(environment["CI_HOST_DEVICE_TYPES"], "")

    def test_gitlab_runner_environment_reports_host_device_types(self):
        path = "playbooks/roles/k8s-install-gitlab-runner/templates/gitlab-runner-values.yaml.j2"
        values = self.rendered(
            path, False, pci_device_labels=["nvme-wdc-zn540", "hba-broadcom-sas34xx"],
        )[0]
        environment = tomllib.loads(values["runners"]["config"])["runners"][0]["environment"]
        self.assertIn(
            "CI_HOST_DEVICE_TYPES=nvme-wdc-zn540,hba-broadcom-sas34xx",
            environment,
        )

        values = self.rendered(path, False, pci_device_labels=[])[0]
        environment = tomllib.loads(values["runners"]["config"])["runners"][0]["environment"]
        self.assertIn("CI_HOST_DEVICE_TYPES=", environment)

    def test_provider_values_render_with_and_without_proxy(self):
        for proxy in (False, True):
            with self.subTest(proxy=proxy):
                values = self.rendered(
                    "playbooks/roles/k8s-install-kubevirt-actions-runner-controller/templates/arc-vm-scale-set-values.yaml.j2",
                    proxy,
                )[0]
                pod = values["template"]["spec"]
                self.check_mounts(pod, {v["name"] for v in pod["volumes"]})
                self.assertEqual(pod["initContainers"][0]["command"], ["python3", "/app/client.py", "init"])
                self.assertEqual(pod["containers"][0]["env"][0]["value"], "/ci/credentials/config")
                values = self.rendered(
                    "playbooks/roles/k8s-install-gitlab-runner/templates/gitlab-runner-values.yaml.j2",
                    proxy,
                )[0]
                runner = tomllib.loads(values["runners"]["config"])["runners"][0]
                self.assertIn("KUBECONFIG=/ci/credentials/config", runner["environment"])
                self.assertIn("FF_USE_ADVANCED_POD_SPEC_CONFIGURATION=true", runner["environment"])
                executor = runner["kubernetes"]
                pod = yaml.safe_load(executor["pod_spec"][0]["patch"])
                volumes = {v["name"] for v in pod.get("volumes", [])}
                for kind in ("empty_dir", "config_map"):
                    volumes.update(v["name"] for v in executor["volumes"].get(kind, []))
                self.check_mounts(pod, volumes)
                self.assertEqual(pod["initContainers"][0]["command"], ["python3", "/app/client.py", "init"])
                self.assertEqual(executor["service_account"], "kubevirt-actions-runner")
                for kind in ("build", "helper", "service", "init_permissions"):
                    security = executor[kind + "_container_security_context"]
                    self.assertTrue(security["run_as_non_root"])
                    self.assertEqual(security["capabilities"]["drop"], ["ALL"])

    def test_registration_matches_the_broker_identity_namespace(self):
        for source in ("gh-runner-test", "gl-runner-test"):
            expected = server.identity_namespace(source)
            resources = self.rendered(
                "playbooks/roles/k8s-install-ci-workload-broker/templates/client.yaml.j2", False,
                ci_runner_namespace=source, ci_identity_namespace=expected,
                ci_workload_settings={"identity_namespace": expected, "resources": render("workloads.yaml.j2")},
                ci_broker_tls={"resources": [{"data": {"tls.crt": base64.b64encode(b"fixture certificate").decode()}}]},
            )
            namespaces = {item["metadata"]["name"]: item for item in resources if item["kind"] == "Namespace"}
            self.assertEqual(namespaces[source]["metadata"]["labels"][server.ACCEPTING], "true")
            self.assertIn(expected, namespaces)
            bindings = [item for item in resources if item["kind"] == "RoleBinding"]
            self.assertTrue(any(item["metadata"]["namespace"] == expected for item in bindings))
            self.assertFalse(any(item["kind"] == "ClusterRoleBinding" for item in resources))

    def test_policy_tasks_resolve_the_registered_identity(self):
        for prefix, role in (
            ("gh", "k8s-install-kubevirt-actions-runner-controller"),
            ("gl", "k8s-install-gitlab-runner"),
        ):
            tasks = yaml.safe_load((ROOT / "playbooks/roles" / role / "tasks/main.yaml").read_text())
            task = next(item for item in tasks if any(
                "ci-workload-policy.yaml.j2" in str(value) for value in item.get("loop", [])
            ))
            environment = Environment(undefined=StrictUndefined)
            environment.filters["hash"] = lambda value, algorithm: hashlib.new(algorithm, value.encode()).hexdigest()
            resolved = {
                key: environment.from_string(value).render(runner_set_name="test")
                for key, value in task["vars"].items()
            }
            self.assertEqual(resolved["runner_identity_namespace"], server.identity_namespace(prefix + "-runner-test"))

    def test_proxy_ca_reaches_the_shared_vm_namespace_before_registration(self):
        for prefix, role in (
            ("gh", "k8s-install-kubevirt-actions-runner-controller"),
            ("gl", "k8s-install-gitlab-runner"),
        ):
            with self.subTest(role=role):
                tasks = yaml.safe_load((ROOT / "playbooks/roles" / role / "tasks/main.yaml").read_text())
                registration = next(
                    index for index, task in enumerate(tasks)
                    if task.get("include_role", {}).get("tasks_from") == "client"
                )
                copies = [
                    index for index, task in enumerate(tasks)
                    if task.get("kubernetes.core.k8s", {}).get("definition", {}).get("metadata") == {
                        "name": "mitmproxy-ca-cert",
                        "namespace": prefix + "-runner-{{ runner_set_name }}-vm",
                    }
                ]
                self.assertEqual(len(copies), 1)
                self.assertLess(copies[0], registration)
                self.assertEqual(tasks[copies[0]]["when"], "mitmproxy_enabled")

    def test_workloads_give_both_job_namespaces_the_proxy_ca(self):
        ca = {"metadata": {"name": "mitmproxy-ca-cert"},
              "data": {"ca-certificates.crt": "bundle", "mitmproxy-ca-cert.pem": "ca"}}
        resources = render("workloads.yaml.j2", mitmproxy_enabled=True, ci_vm_configmaps={"resources": [ca]})
        copies = {item["metadata"]["namespace"]: item["data"] for item in resources
                  if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "mitmproxy-ca-cert"}
        self.assertEqual(set(copies), {"$VM_NAMESPACE", "$BUILD_NAMESPACE"})
        self.assertIn("ca-certificates.crt", copies["$BUILD_NAMESPACE"])

    def test_workload_service_is_independent_of_kpd(self):
        plays = yaml.safe_load((ROOT / "playbooks/install-k8s-requirements.yaml").read_text())
        broker_play = next(
            play for play in plays
            if any(task.get("include_role", {}).get("name") == "k8s-install-ci-workload-broker"
                   for task in play.get("tasks", []))
        )
        kpd_tasks = [
            task for play in plays for task in play.get("tasks", [])
            if task.get("include_role", {}).get("name") == "k8s-install-kernel-patches-daemon"
        ]
        self.assertFalse(any(
            task.get("include_role", {}).get("name") == "k8s-install-kernel-patches-daemon"
            for task in broker_play.get("tasks", [])
        ))
        self.assertEqual(len(kpd_tasks), 1)
        self.assertIn("install_kpd", kpd_tasks[0]["when"])

    def test_teardown_filters_namespaces_and_pauses_before_deleting(self):
        spec = importlib.util.spec_from_file_location("ci_redeploy_test", ROOT / "redeploy.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        selected = types.SimpleNamespace(namespace=SOURCE, release="fixture", label="fixture")
        labels = {server.MANAGED: "true", server.SOURCE_NAMESPACE: SOURCE, server.OWNER: FIRST}
        resources = [
            {"metadata": {"name": "ci-vm-" + FIRST, "labels": labels}},
            {"metadata": {"name": "kube-system", "labels": labels}},
            {"metadata": {"name": "ci-build-" + SECOND, "labels": labels}},
            {"metadata": {"name": "ci-build-" + FIRST, "labels": dict(labels, **{
                server.SOURCE_NAMESPACE: "gh-runner-other",
            })}},
        ]
        with patch.object(module, "run_capture", return_value=json.dumps({"items": resources})):
            self.assertEqual(module.workload_namespaces(selected), ["ci-vm-" + FIRST])
        with patch.object(module, "run_capture", return_value="namespace/" + SOURCE), \
                patch.object(module, "workload_namespaces", side_effect=[["ci-vm-" + FIRST], []]), \
                patch.object(module, "_log"), patch.object(module, "run") as commands:
            module.terminate(selected, dry_run=False)
            self.assertEqual(commands.call_args_list[0].args[0], [
                "kubectl", "label", "namespace", SOURCE,
                "ci.blktests.io/accept-workloads=false", "--overwrite",
            ])
            self.assertTrue(any(call.args[0][1:4] == ["delete", "namespace", "ci-vm-" + FIRST]
                                for call in commands.call_args_list))

    def load_redeploy(self):
        spec = importlib.util.spec_from_file_location("ci_redeploy_test", ROOT / "redeploy.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        return module

    def redeploy_args(self, overview_file):
        return [
            "--skip-ssh-check", "--skip-install-requirements", "--yes",
            "--overview-file", str(overview_file),
            "--kubeconfig", "/tmp/fixture-kubeconfig",
        ]

    def prepare_redeploy_main(self, module, scale_set):
        return (
            patch.object(module, "preflight"),
            patch.object(module, "resolve_kubeconfig", return_value=("/tmp/fixture-kubeconfig", "cli")),
            patch.object(module, "discover", return_value=[scale_set]),
        )

    def test_discover_recovers_runner_group_from_helm_values(self):
        module = self.load_redeploy()
        calls = []

        def run_capture(command):
            calls.append(command)
            if command[:3] == ["helm", "list", "-A"]:
                return json.dumps([{
                    "name": "arc-vm-fixture",
                    "namespace": "gh-runner-fixture",
                }])
            if command[:3] == ["helm", "get", "values"]:
                return json.dumps({
                    "githubConfigUrl": "https://github.com/example",
                    "runnerGroup": "restricted",
                })
            raise AssertionError(command)

        with patch.object(module, "run_capture", side_effect=run_capture), \
                patch.object(module, "_log"):
            scale_sets = module.discover([module.GITHUB])

        self.assertEqual(len(scale_sets), 1)
        self.assertEqual(scale_sets[0].config_url, "https://github.com/example")
        self.assertEqual(scale_sets[0].runner_group, "restricted")
        self.assertEqual(sum(call[:3] == ["helm", "get", "values"] for call in calls), 1)

    def test_discover_falls_back_to_runner_group_from_autoscaling_runner_set(self):
        module = self.load_redeploy()
        calls = []

        def run_capture(command):
            calls.append(command)
            if command[:3] == ["helm", "list", "-A"]:
                return json.dumps([{
                    "name": "arc-vm-fixture",
                    "namespace": "gh-runner-fixture",
                }])
            if command[:3] == ["helm", "get", "values"]:
                return json.dumps({"githubConfigUrl": "https://github.com/example"})
            if command[:3] == ["kubectl", "get", "autoscalingrunnerset"]:
                return json.dumps({"items": [{
                    "spec": {
                        "githubConfigUrl": "https://github.com/example",
                        "runnerGroup": "restricted",
                    },
                }]})
            raise AssertionError(command)

        with patch.object(module, "run_capture", side_effect=run_capture), \
                patch.object(module, "_log"):
            scale_sets = module.discover([module.GITHUB])

        self.assertEqual(len(scale_sets), 1)
        self.assertEqual(scale_sets[0].runner_group, "restricted")
        self.assertEqual(sum(call[:3] == ["helm", "get", "values"] for call in calls), 1)

    def test_recreate_argv_always_passes_runner_group(self):
        module = self.load_redeploy()
        scale_set = module.RunnerScaleSet(
            kind=module.GITHUB, release="arc-vm-fixture", namespace="gh-runner-fixture",
            name="fixture", config_url="https://github.com/example", runner_group="restricted",
        )
        extra_vars = json.loads(module.recreate_argv(scale_set)[-1])
        self.assertEqual(extra_vars["runner_group"], "restricted")

        scale_set.runner_group = ""
        extra_vars = json.loads(module.recreate_argv(scale_set)[-1])
        self.assertEqual(extra_vars["runner_group"], "")

    def test_overview_persists_runner_group_and_reads_old_logs(self):
        module = self.load_redeploy()
        scale_set = module.RunnerScaleSet(
            kind=module.GITHUB, release="arc-vm-fixture", namespace="gh-runner-fixture",
            name="fixture", config_url="https://github.com/example", runner_group="restricted",
        )
        overview = module.build_overview([scale_set])
        self.assertIn("    runner_group: restricted", overview)

        with tempfile.TemporaryDirectory() as directory:
            overview_file = Path(directory) / "recovery.log"
            overview_file.write_text(overview)
            loaded, _ = module.parse_overview(overview_file)
            self.assertEqual(loaded[0].runner_group, "restricted")

            overview_file.write_text(
                "[github] fixture\n"
                "    url: https://github.com/example\n"
                "    namespace: gh-runner-fixture\n"
                "    release: arc-vm-fixture\n"
            )
            loaded, _ = module.parse_overview(overview_file)
        self.assertEqual(loaded[0].runner_group, "")

    def test_recovery_file_write_failure_stops_before_mutations(self):
        module = self.load_redeploy()
        scale_set = module.RunnerScaleSet(
            kind=module.GITHUB, release="arc-vm-fixture", namespace="gh-runner-fixture",
            name="fixture", config_url="https://github.com/example",
        )
        with tempfile.TemporaryDirectory() as directory:
            overview_file = Path(directory) / "recovery.log"
            messages = []
            patches = self.prepare_redeploy_main(module, scale_set)
            with patch.dict(os.environ), patches[0], patches[1], patches[2], \
                    patch.object(module, "_log", side_effect=messages.append), \
                    patch.object(module, "run") as commands, \
                    patch.object(Path, "write_text", side_effect=OSError("read-only")):
                with self.assertRaises(module.RedeployError) as raised:
                    module.main(self.redeploy_args(overview_file))
            commands.assert_not_called()
            self.assertIn("could not write recovery file", str(raised.exception))
            self.assertTrue(any("Stopped at step: write recovery file" in line for line in messages))
            self.assertTrue(any("Steps already ran:" in line for line in messages))
            self.assertTrue(any("Recovery file:" in line and str(overview_file) in line for line in messages))
            self.assertTrue(any("--from-log" in line for line in messages))

    def test_failed_uninstall_stops_before_later_mutations(self):
        module = self.load_redeploy()
        scale_set = module.RunnerScaleSet(
            kind=module.GITHUB, release="arc-vm-fixture", namespace="gh-runner-fixture",
            name="fixture", config_url="https://github.com/example",
        )
        calls = []
        messages = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[:2] == ["helm", "uninstall"]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        patches = self.prepare_redeploy_main(module, scale_set)
        with tempfile.TemporaryDirectory() as directory:
            overview_file = Path(directory) / "recovery.log"
            with patch.dict(os.environ), patches[0], patches[1], patches[2], \
                    patch.object(module, "run_capture", return_value="namespace/gh-runner-fixture"), \
                    patch.object(module.subprocess, "run", side_effect=fake_run), \
                    patch.object(module, "_log", side_effect=messages.append):
                with self.assertRaises(module.RedeployError) as raised:
                    module.main(self.redeploy_args(overview_file))
        self.assertIn("helm uninstall arc-vm-fixture", str(raised.exception))
        self.assertEqual([command[:2] for command in calls], [
            ["kubectl", "label"], ["helm", "uninstall"],
        ])
        self.assertTrue(any("Steps already ran:" in line for line in messages))
        self.assertTrue(any("kubectl label namespace gh-runner-fixture" in line for line in messages))
        self.assertFalse(any(command[1:2] == ["delete"] for command in calls))

    def test_redeploy_failure_does_not_skip_later_scale_sets(self):
        module = self.load_redeploy()
        scale_sets = [
            module.RunnerScaleSet(
                kind=module.GITHUB, release=f"arc-vm-{name}", namespace=f"gh-runner-{name}",
                name=name, config_url=f"https://github.com/{name}",
            )
            for name in ("first", "second")
        ]
        recreated = []
        messages = []

        def fake_recreate(scale_set, **kwargs):
            recreated.append(scale_set.name)
            if scale_set.name == "first":
                raise module.RedeployError("fixture recreate failure")

        with tempfile.TemporaryDirectory() as directory:
            overview_file = Path(directory) / "recovery.log"
            with patch.dict(os.environ), \
                    patch.object(module, "preflight"), \
                    patch.object(module, "resolve_kubeconfig",
                                 return_value=("/tmp/fixture-kubeconfig", "cli")), \
                    patch.object(module, "discover", return_value=scale_sets), \
                    patch.object(module, "terminate"), \
                    patch.object(module, "wait_for_teardown"), \
                    patch.object(module, "recreate", side_effect=fake_recreate), \
                    patch.object(module, "repair_listener", return_value=None), \
                    patch.object(module, "_log", side_effect=messages.append):
                result = module.main(self.redeploy_args(overview_file))

        self.assertEqual(result, 1)
        self.assertEqual(recreated, ["first", "second"])
        self.assertTrue(any("github:first: fixture recreate failure" in line for line in messages))
        self.assertTrue(any("Steps already ran:" in line for line in messages))
        self.assertTrue(any("Recovery file:" in line and str(overview_file) in line for line in messages))
        self.assertTrue(any("--from-log" in line for line in messages))

    def test_not_found_mutation_is_tolerated(self):
        module = self.load_redeploy()
        command = ["helm", "uninstall", "fixture", "-n", "gh-runner-fixture"]
        proc = subprocess.CompletedProcess(
            command, 1, stdout="", stderr="Error: release not found",
        )
        with patch.object(module.subprocess, "run", return_value=proc), patch.object(module, "_log"):
            self.assertEqual(module.run(command, allow_not_found=True), 0)


if __name__ == "__main__":
    unittest.main()
