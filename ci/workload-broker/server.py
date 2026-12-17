#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

"""Provision one Kubernetes security domain per authenticated runner pod."""

from collections import OrderedDict, deque
import copy
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import ssl
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

PREFIX = "ci.blktests.io/"
OWNER = PREFIX + "runner-uid"
MANAGED = PREFIX + "managed"
SOURCE_NAMESPACE = PREFIX + "source-namespace"
SOURCE_POD = PREFIX + "source-pod"
REVISION = PREFIX + "policy-revision"
ACCEPTING = PREFIX + "accept-workloads"
CLIENT = PREFIX + "workload-client"
UID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
NAME = re.compile(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?")
DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?")
SERVICE_ACCOUNT = re.compile(
    r"system:serviceaccount:([a-z0-9](?:[-a-z0-9]*[a-z0-9])?):kubevirt-actions-runner",
)
RUNNER_NAMESPACE = re.compile(r"(?:gh|gl)-runner-[a-z0-9-]+")
RESERVED_NAMESPACE = re.compile(r"default|kube-.*|ci-.*")
RESOURCE_PATHS = {
    "Namespace": ("/api/v1", "namespaces"),
    "ServiceAccount": ("/api/v1", "serviceaccounts"),
    "Secret": ("/api/v1", "secrets"),
    "ConfigMap": ("/api/v1", "configmaps"),
    "Pod": ("/api/v1", "pods"),
    "LimitRange": ("/api/v1", "limitranges"),
    "ResourceQuota": ("/api/v1", "resourcequotas"),
    "NetworkPolicy": ("/apis/networking.k8s.io/v1", "networkpolicies"),
    "RoleBinding": ("/apis/rbac.authorization.k8s.io/v1", "rolebindings"),
}


class Denied(Exception):
    pass


class APIError(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Kubernetes returned HTTP {status}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def resource_path(kind, namespace="", name=""):
    base, plural = RESOURCE_PATHS[kind]
    if kind != "Namespace":
        base += "/namespaces/" + quote(namespace, safe="")
    path = base + "/" + plural
    return path + ("/" + quote(name, safe="") if name else "")


def identity_namespace(namespace):
    return "ci-identities-" + hashlib.sha256(namespace.encode()).hexdigest()[:32]


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class Kubernetes:
    def __init__(self):
        self.account = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        if ":" in host:
            host = f"[{host}]"
        self.url = f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443')}"
        context = ssl.create_default_context(cafile=str(self.account / "ca.crt"))
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())

    def request(self, method, path, data=None):
        body = json.dumps(data).encode() if data is not None else None
        request = Request(self.url + path, body, method=method, headers={
            "Authorization": "Bearer " + (self.account / "token").read_text().strip(),
            "Content-Type": "application/json",
        })
        try:
            with self.opener.open(request, timeout=15) as response:
                content = response.read(4 * 1024 * 1024 + 1)
                if len(content) > 4 * 1024 * 1024:
                    raise APIError(502)
                return json.loads(content)
        except HTTPError as error:
            raise APIError(error.code) from None

    def get(self, kind, namespace="", name=""):
        return self.request("GET", resource_path(kind, namespace, name))

    def ensure(self, resource):
        metadata = resource["metadata"]
        path = resource_path(resource["kind"], metadata.get("namespace", ""))
        try:
            return self.request("POST", path, resource)
        except APIError as error:
            if error.status != 409:
                raise
        existing = self.get(resource["kind"], metadata.get("namespace", ""), metadata["name"])
        if existing["metadata"].get("deletionTimestamp"):
            raise Denied("workload is being removed")
        for field in ("labels", "annotations"):
            if any(existing["metadata"].get(field, {}).get(key) != value
                   for key, value in metadata.get(field, {}).items()):
                raise Denied("resource ownership or policy differs")
        return existing

    def delete(self, kind, namespace="", name="", uid=None):
        options = {"apiVersion": "v1", "kind": "DeleteOptions"}
        if uid:
            options["preconditions"] = {"uid": uid}
        try:
            self.request("DELETE", resource_path(kind, namespace, name), options)
        except APIError as error:
            if error.status != 404:
                raise


class Broker:
    def __init__(self, api, now=time.time):
        self.api = api
        self.now = now
        self.lock = threading.Lock()
        self.log_opener = build_opener(ProxyHandler({}), NoRedirect())

    @staticmethod
    def accepted_source(namespace):
        metadata = namespace["metadata"]
        name = metadata.get("name", "")
        return bool(
            RUNNER_NAMESPACE.fullmatch(name)
            or (metadata.get("labels", {}).get(CLIENT) == "true"
                and not RESERVED_NAMESPACE.fullmatch(name))
        )

    def source_pod(self, namespace, name, uid):
        source = self.api.get("Namespace", name=namespace)
        if not self.accepted_source(source):
            raise Denied("runner credential required")
        if source["metadata"].get("labels", {}).get(ACCEPTING) != "true":
            raise Denied("runner is not accepting workloads")
        pod = self.api.get("Pod", namespace, name)
        if (pod["metadata"]["uid"] != uid or pod["metadata"].get("deletionTimestamp")
                or pod.get("status", {}).get("phase") in ("Succeeded", "Failed")
                or pod["spec"].get("serviceAccountName") != "kubevirt-actions-runner"):
            raise Denied("runner is not accepting workloads")
        return pod

    def authenticate(self, token):
        if not token or len(token) > 8192:
            raise Denied("invalid credential")
        review = self.api.request("POST", "/apis/authentication.k8s.io/v1/tokenreviews", {
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenReview", "spec": {"token": token},
        }).get("status", {})
        user = review.get("user", {})
        match = SERVICE_ACCOUNT.fullmatch(user.get("username", ""))
        if not review.get("authenticated") or not match:
            raise Denied("runner credential required")
        namespace = match[1]
        if (not RUNNER_NAMESPACE.fullmatch(namespace)
                and RESERVED_NAMESPACE.fullmatch(namespace)):
            raise Denied("runner credential required")
        extra = user.get("extra", {})
        uids = extra.get("authentication.kubernetes.io/pod-uid", [])
        names = extra.get("authentication.kubernetes.io/pod-name", [])
        if (len(uids) != 1 or len(names) != 1 or not UID.fullmatch(uids[0])
                or len(names[0]) > 253 or not NAME.fullmatch(names[0])):
            raise Denied("pod-bound credential required")
        uid, name = uids[0], names[0]
        pod = self.source_pod(namespace, name, uid)
        settings = json.loads(
            self.api.get("ConfigMap", namespace, "ci-workload-settings")["data"]["settings.json"],
        )
        if settings["identity_namespace"] != identity_namespace(namespace):
            raise Denied("invalid runner registration")
        lifetime = int(settings["max_session_seconds"])
        if not 600 <= lifetime <= 172800:
            raise Denied("invalid workload lifetime")
        if self.now() >= timestamp(pod["metadata"]["creationTimestamp"]) + lifetime:
            raise Denied("workload lifetime exceeded")
        return {
            "uid": uid, "pod": name, "namespace": namespace, "settings": settings,
            "created": pod["metadata"]["creationTimestamp"],
            "vm_namespace": "ci-vm-" + uid, "build_namespace": "ci-build-" + uid,
            "account": "ci-job-" + uid,
        }

    @staticmethod
    def labels(identity):
        return {
            MANAGED: "true", OWNER: identity["uid"],
            SOURCE_NAMESPACE: identity["namespace"],
        }

    def credentials(self, identity):
        settings = identity["settings"]
        replacements = {
            "$VM_NAMESPACE": identity["vm_namespace"],
            "$BUILD_NAMESPACE": identity["build_namespace"],
            "$IDENTITY_NAMESPACE": settings["identity_namespace"],
            "$ACCOUNT": identity["account"],
            "$POD_UID": identity["uid"],
        }

        def replace(value):
            if isinstance(value, dict):
                return {key: replace(item) for key, item in value.items()}
            if isinstance(value, list):
                return [replace(item) for item in value]
            return replacements.get(value, value) if isinstance(value, str) else value

        revision = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        labels = self.labels(identity)
        annotation = {REVISION: revision, SOURCE_POD: identity["pod"]}
        with self.lock:
            # Authentication is checked again under the lock by verifying the
            # source object. Provisioning and cleanup cannot race each other.
            self.source_pod(identity["namespace"], identity["pod"], identity["uid"])
            owners = []
            for template in settings["resources"]:
                resource = replace(copy.deepcopy(template))
                metadata = resource["metadata"]
                metadata.setdefault("labels", {}).update(labels)
                metadata.setdefault("annotations", {}).update(annotation)
                stored = self.api.ensure(resource)
                if resource["kind"] == "Namespace":
                    owners.append({
                        "apiVersion": "v1", "kind": "Namespace",
                        "name": metadata["name"], "uid": stored["metadata"]["uid"],
                    })
            metadata = {
                "name": identity["account"], "namespace": settings["identity_namespace"],
                "labels": labels, "annotations": annotation,
                "ownerReferences": owners,
            }
            self.api.ensure({
                "apiVersion": "v1", "kind": "ServiceAccount", "metadata": metadata,
                "automountServiceAccountToken": False,
            })
            binding = self.api.ensure({
                "apiVersion": "v1", "kind": "Secret", "metadata": metadata, "type": "Opaque",
            })
            self.source_pod(identity["namespace"], identity["pod"], identity["uid"])
            token = self.api.request(
                "POST",
                resource_path("ServiceAccount", settings["identity_namespace"], identity["account"]) + "/token",
                {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {
                    "expirationSeconds": 600,
                    "boundObjectRef": {
                        "apiVersion": "v1", "kind": "Secret", "name": identity["account"],
                        "uid": binding["metadata"]["uid"],
                    },
                }},
            )["status"]
        return {
            "uid": identity["uid"], "vm_namespace": identity["vm_namespace"],
            "build_namespace": identity["build_namespace"],
            "credential": {
                "apiVersion": "client.authentication.k8s.io/v1", "kind": "ExecCredential",
                "status": {"token": token["token"], "expirationTimestamp": token["expirationTimestamp"]},
            },
        }

    def logs(self, identity, pod_name):
        if len(pod_name) > 253 or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", pod_name):
            raise Denied("invalid pod name")
        try:
            pod = self.api.get("Pod", identity["vm_namespace"], pod_name)
        except APIError as error:
            if error.status == 404:
                raise Denied("pod does not belong to the workload") from error
            raise
        if pod["metadata"].get("labels", {}).get(OWNER) != identity["uid"]:
            raise Denied("pod does not belong to the workload")
        query = '{namespace=' + json.dumps(identity["vm_namespace"]) + ',container="guest-console-log",pod=' + json.dumps(pod_name) + '}'
        start = int(timestamp(pod["metadata"]["creationTimestamp"]) * 1_000_000_000)
        end = int(self.now() * 1_000_000_000)
        seen = set()
        total = 0
        while start <= end:
            parameters = urlencode({
                "query": query, "direction": "forward", "limit": "5000",
                "start": str(start), "end": str(end),
            })
            url = os.environ.get("LOKI_URL", "http://loki.logging.svc.cluster.local:3100")
            with self.log_opener.open(url + "/loki/api/v1/query_range?" + parameters, timeout=15) as response:
                content = response.read(8 * 1024 * 1024 + 1)
            if len(content) > 8 * 1024 * 1024:
                raise Denied("log page exceeds the supported size")
            result = json.loads(content)
            if result.get("status") != "success":
                raise APIError(502)
            rows = sorted(
                (int(stamp), line)
                for stream in result["data"]["result"]
                for stamp, line in stream["values"]
            )
            fresh = [row for row in rows if row not in seen]
            if len(rows) >= 5000 and not fresh:
                raise Denied("log page cannot advance")
            for stamp, line in fresh:
                total += len(line.encode()) + 1
                if total > 256 * 1024 * 1024:
                    raise Denied("workload log allowance exceeded")
                yield line + "\n"
            if len(rows) < 5000:
                return
            start = rows[-1][0]
            seen = {row for row in rows if row[0] == start}

    def cleanup(self):
        path = resource_path("Namespace") + "?" + urlencode({"labelSelector": MANAGED + "=true"})
        namespaces = self.api.request("GET", path)["items"]
        for namespace in namespaces:
            metadata = namespace["metadata"]
            labels = metadata.get("labels", {})
            uid = labels.get(OWNER, "")
            source = labels.get(SOURCE_NAMESPACE, "")
            pod_name = metadata.get("annotations", {}).get(SOURCE_POD, "")
            if (not UID.fullmatch(uid)
                    or metadata["name"] not in ("ci-vm-" + uid, "ci-build-" + uid)
                    or len(source) > 63 or not DNS_LABEL.fullmatch(source)
                    or not NAME.fullmatch(pod_name)):
                continue
            with self.lock:
                try:
                    registration = self.api.get("Namespace", name=source)
                    if (not self.accepted_source(registration)
                            or registration["metadata"].get("labels", {}).get(ACCEPTING) != "true"):
                        alive = False
                    else:
                        pod = self.api.get("Pod", source, pod_name)
                        settings = json.loads(
                            self.api.get("ConfigMap", source, "ci-workload-settings")["data"]["settings.json"],
                        )
                        alive = (
                            pod["metadata"]["uid"] == uid
                            and not pod["metadata"].get("deletionTimestamp")
                            and pod.get("status", {}).get("phase") not in ("Succeeded", "Failed")
                            and self.now() < timestamp(pod["metadata"]["creationTimestamp"]) + int(settings["max_session_seconds"])
                        )
                except APIError as error:
                    if error.status != 404:
                        if error.status != 403:
                            continue
                        try:
                            self.api.get("Namespace", name=source)
                            continue
                        except APIError as namespace_error:
                            if namespace_error.status != 404:
                                continue
                    alive = False
                if alive:
                    continue
                # Revoke credentials before requesting asynchronous namespace deletion.
                identities = identity_namespace(source)
                self.api.delete("Secret", identities, "ci-job-" + uid)
                self.api.delete("ServiceAccount", identities, "ci-job-" + uid)
                self.api.delete("Namespace", name=metadata["name"], uid=metadata["uid"])


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, broker, context=None):
        self.broker = broker
        self.context = context
        self.slots = threading.BoundedSemaphore(16)
        self.counts = {}
        self.recent = OrderedDict()
        self.count_lock = threading.Lock()
        super().__init__(address, Handler)

    def get_request(self):
        connection, address = super().get_request()
        if self.context:
            connection = self.context.wrap_socket(
                connection, server_side=True, do_handshake_on_connect=False,
            )
        return connection, address

    def release(self, address):
        with self.count_lock:
            self.counts[address[0]] -= 1
            if not self.counts[address[0]]:
                del self.counts[address[0]]
        self.slots.release()

    def process_request(self, request, address):
        request.settimeout(5)
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        with self.count_lock:
            now = time.monotonic()
            history = self.recent.setdefault(address[0], deque())
            self.recent.move_to_end(address[0])
            while history and history[0] <= now - 60:
                history.popleft()
            if self.counts.get(address[0], 0) >= 2 or len(history) >= 60:
                self.slots.release()
                self.shutdown_request(request)
                return
            history.append(now)
            self.counts[address[0]] = self.counts.get(address[0], 0) + 1
            while len(self.recent) > 4096:
                self.recent.popitem(last=False)
        try:
            super().process_request(request, address)
        except BaseException:
            self.release(address)
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.release(address)

    def handle_error(self, request, address):
        # Never include request bodies or credentials in a traceback.
        print("workload broker request failed", flush=True)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        if isinstance(self.request, ssl.SSLSocket):
            self.request.do_handshake()
        self.request.settimeout(20)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, content):
        encoded = json.dumps(content).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self):
        if self.path == "/healthz":
            self.reply(200, {"ready": True})
        elif self.path == "/readyz":
            try:
                self.server.broker.api.get("Namespace", name="ci-system")
                self.reply(200, {"ready": True})
            except (APIError, OSError, ValueError):
                self.reply(503, {"ready": False})
        else:
            self.reply(405, {"error": "POST required"})

    def do_POST(self):
        if self.path not in ("/v1/credentials", "/v1/logs"):
            self.reply(404, {"error": "unknown endpoint"})
            return
        streaming = False
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096 or self.headers.get("Transfer-Encoding"):
                raise Denied("unsupported request body")
            authorization = self.headers.get("Authorization", "")
            if not authorization.startswith("Bearer "):
                raise Denied("credential required")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise Denied("object required")
            identity = self.server.broker.authenticate(authorization[7:])
            if self.path == "/v1/credentials":
                if payload:
                    raise Denied("credential requests have no parameters")
                self.reply(200, self.server.broker.credentials(identity))
                return
            if set(payload) != {"pod"} or not isinstance(payload["pod"], str):
                raise Denied("pod name required")
            # Validate the first page before sending a successful response.
            iterator = self.server.broker.logs(identity, payload["pod"])
            first = next(iterator, "")
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            streaming = True
            self.wfile.write(json.dumps({"line": first}).encode() + b"\n")
            for line in iterator:
                self.wfile.write(json.dumps({"line": line}).encode() + b"\n")
            self.wfile.write(b'{"complete":true}\n')
        except Denied:
            if not streaming:
                self.reply(403, {"error": "request denied"})
        except (APIError, OSError, ValueError, KeyError, TypeError):
            if not streaming:
                self.reply(503, {"error": "workload service unavailable"})


def main():
    broker = Broker(Kubernetes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain("/etc/ci-broker/tls.crt", "/etc/ci-broker/tls.key")
    server = Server(("0.0.0.0", 8443), broker, context)

    def collect():
        while True:
            try:
                broker.cleanup()
            except (APIError, OSError, ValueError, KeyError):
                print("workload cleanup will retry", flush=True)
            time.sleep(30)

    threading.Thread(target=collect, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
