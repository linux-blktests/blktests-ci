#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

"""Runner bootstrap and kubectl exec-credential client for the workload service."""

from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import shutil
import ssl
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
DIRECTORY = Path("/ci/credentials")
URL = "https://ci-workload-broker.ci-system.svc.cluster.local:8443"
CA = "/etc/ci-broker/ca.crt"
RETRY_SECONDS = 60


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(endpoint, payload=None, timeout=30):
    context = ssl.create_default_context(cafile=CA)
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
    return opener.open(Request(
        URL + endpoint, json.dumps(payload or {}).encode(), method="POST",
        headers={
            "Authorization": "Bearer " + (ACCOUNT / "token").read_text().strip(),
            "Content-Type": "application/json",
        },
    ), timeout=timeout)


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(value, output)
            output.flush()
            os.fchmod(output.fileno(), 0o600)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def failure_reason(error):
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, URLError):
        return f"URLError: {type(error.reason).__name__}"
    return type(error).__name__


def retry_reason(error):
    if isinstance(error, HTTPError):
        return failure_reason(error) if error.code in (502, 503, 504) else None
    if isinstance(error, URLError):
        return failure_reason(error)
    if isinstance(error, (ConnectionError, TimeoutError, ssl.SSLError, http.client.HTTPException)):
        return failure_reason(error)
    return None


def session():
    try:
        value = json.loads((DIRECTORY / "session.json").read_text())
        expiration = datetime.fromisoformat(
            value["credential"]["status"]["expirationTimestamp"].replace("Z", "+00:00"),
        )
        if (expiration - datetime.now(timezone.utc)).total_seconds() >= 60:
            return value
    except (OSError, ValueError, KeyError):
        pass
    deadline = time.monotonic() + RETRY_SECONDS
    delay = 0.5
    last_error = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if last_error is not None:
                raise last_error
            raise TimeoutError
        try:
            with request("/v1/credentials", timeout=min(30, remaining)) as response:
                content = response.read(65537)
            break
        except Exception as error:
            reason = retry_reason(error)
            if reason is None:
                raise
            last_error = error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            retry_delay = min(delay, 5)
            if retry_delay >= remaining:
                time.sleep(remaining)
                raise
            print(
                f"CI workload service request failed ({reason}); retrying in {retry_delay:g} s",
                file=sys.stderr,
            )
            time.sleep(retry_delay)
            delay = min(delay * 2, 5)
    if len(content) > 65536:
        raise ValueError("oversized credential response")
    value = json.loads(content)
    write_json(DIRECTORY / "session.json", value)
    return value


def initialize():
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    if Path(__file__).resolve() != DIRECTORY / "client.py":
        shutil.copyfile(__file__, DIRECTORY / "client.py")
        (DIRECTORY / "client.py").chmod(0o644)
    value = session()
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    if ":" in host:
        host = f"[{host}]"
    write_json(DIRECTORY / "config", {
        "apiVersion": "v1", "kind": "Config",
        "clusters": [{"name": "ci", "cluster": {
            "server": f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443')}",
            "certificate-authority": str(ACCOUNT / "ca.crt"),
        }}],
        "users": [{"name": "workload", "user": {"exec": {
            "apiVersion": "client.authentication.k8s.io/v1",
            "command": "python3", "args": [str(DIRECTORY / "client.py"), "token"],
            "interactiveMode": "Never",
        }}}],
        "contexts": [{"name": "ci", "context": {
            "cluster": "ci", "user": "workload", "namespace": value["build_namespace"],
        }}],
        "current-context": "ci",
    })


def logs(pod, destination):
    destination = Path(destination)
    with tempfile.NamedTemporaryFile(mode="wb", dir=destination.parent, delete=False) as output:
        temporary = Path(output.name)
        complete = False
        try:
            with request("/v1/logs", {"pod": pod}) as response:
                for record in response:
                    item = json.loads(record)
                    if item.get("complete") is True:
                        complete = True
                    elif "line" in item and not complete:
                        output.write(item["line"].encode())
                    else:
                        raise ValueError("invalid log stream")
            if not complete:
                raise ValueError("incomplete log stream")
            output.flush()
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    try:
        command = sys.argv[1]
        if command == "init":
            initialize()
        elif command == "token":
            print(json.dumps(session()["credential"]))
        elif command in ("uid", "vm_namespace", "build_namespace"):
            print(session()[command])
        elif command == "logs" and len(sys.argv) == 4:
            logs(sys.argv[2], sys.argv[3])
        else:
            raise ValueError("unsupported workload-client command")
    except (OSError, ValueError, KeyError, IndexError, http.client.HTTPException) as error:
        # Credential failures must never print token contents or response bodies.
        print(f"CI workload service request failed ({failure_reason(error)}).", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
