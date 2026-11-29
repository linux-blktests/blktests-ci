#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

"""Build an infrastructure image through the registry's Kubernetes admin path."""

import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import tempfile
import time


def registry_pod(kubectl):
    result = subprocess.run(
        [*kubectl, "get", "pods", "-n", "docker-registry", "-l", "app=registry",
         "-o", "json"], check=True, capture_output=True, text=True,
    )
    ready = [
        pod["metadata"]["name"]
        for pod in json.loads(result.stdout)["items"]
        if not pod["metadata"].get("deletionTimestamp")
        and any(condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in pod.get("status", {}).get("conditions", []))
        and any(container["name"] == "gateway" for container in pod["spec"]["containers"])
    ]
    if len(ready) != 1:
        raise ValueError("deploy the registry role first and wait for one ready registry pod")
    return ready[0]


def forwarding_port(process):
    deadline = time.monotonic() + 30
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            if not selector.select(max(0, deadline - time.monotonic())):
                break
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                break
            pending += chunk
            match = re.search(rb"Forwarding from 127\.0\.0\.1:(\d+) -> 5001", pending)
            if match:
                return int(match[1])
            if len(pending) > 65536:
                break
    raise ValueError("could not open the registry administration connection")


def publish(repository, build_arguments):
    if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", repository):
        raise ValueError("supply a single registry repository name")
    kubeconfig = os.environ.get("KUBECONFIG")
    if not kubeconfig:
        raise ValueError("KUBECONFIG must explicitly select the deployment cluster")
    kubectl = ["kubectl", "--kubeconfig", os.path.expanduser(kubeconfig)]
    pod = registry_pod(kubectl)
    with tempfile.TemporaryDirectory(prefix="ci-registry-publish-") as temporary:
        with open(Path(temporary) / "forward-errors", "wb") as errors:
            process = subprocess.Popen(
                [*kubectl, "port-forward", "-n", "docker-registry",
                 "--address=127.0.0.1", f"pod/{pod}", ":5001"],
                stdout=subprocess.PIPE, stderr=errors,
            )
            try:
                port = forwarding_port(process)
                metadata = Path(temporary) / "metadata.json"
                subprocess.run(
                    ["docker", "build", "--push", "--metadata-file", str(metadata),
                     "-t", f"127.0.0.1:{port}/{repository}:latest", *build_arguments],
                    check=True, stdout=sys.stderr,
                )
                digest = json.loads(metadata.read_text()).get("containerimage.digest", "")
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                    raise ValueError("Docker did not return a valid published image digest")
                return digest
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                process.stdout.close()


def main():
    if len(sys.argv) < 4 or sys.argv[2] != "--":
        raise ValueError("usage: publish-image.py <repository> -- <docker build arguments>")
    print(publish(sys.argv[1], sys.argv[3:]))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"publish-image: {error}", file=sys.stderr)
        sys.exit(1)
