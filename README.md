# blktests-ci

A collection of Ansible playbooks that bootstrap a Kubernetes cluster geared
towards kernel storage testing, with a focus on making PCIe devices available to
test VMs.

The project provides Continuous Integration (CI) infrastructure for blktests and
similar projects: it builds and tests a kernel on demand whenever a new
storage-related kernel contribution is proposed, on real hardware.

## Table of contents

- [Architecture](#architecture)
- [Getting started](#getting-started)
  - [Install workstation dependencies](#install-workstation-dependencies)
  - [Configure variables and secrets](#configure-variables-and-secrets)
  - [Declare PCIe passthrough devices](#declare-pcie-passthrough-devices)
  - [Install Kubernetes (k3s) on the nodes](#install-kubernetes-k3s-on-the-nodes)
  - [Connect kubectl to your workstation](#connect-kubectl-to-your-workstation)
  - [Install the Kubernetes CI requirements](#install-the-kubernetes-ci-requirements)
  - [Allow the workstation to use the private registry](#allow-the-workstation-to-use-the-private-registry)
- [Optional components](#optional-components)
  - [Corporate proxy (mitmproxy)](#corporate-proxy-mitmproxy)
  - [Kernel Patches Daemon (kpd)](#kernel-patches-daemon-kpd)
- [GitHub runner scale sets](#github-runner-scale-sets)
- [GitLab runners](#gitlab-runners)
- [Redeploying a new version](#redeploying-a-new-version)
- [Running staging and prod side by side](#running-staging-and-prod-side-by-side)
- [Operations and reference](#operations-and-reference)
  - [Kernel builds](#kernel-builds)
  - [Network isolation and shared ConfigMaps](#network-isolation-and-shared-configmaps)
  - [CI binary cache](#ci-binary-cache)
  - [Access logs via Grafana Loki](#access-logs-via-grafana-loki)
  - [Use the private container registry](#use-the-private-container-registry)
  - [The test VM container disk](#the-test-vm-container-disk)
  - [FreeBSD test VMs](#freebsd-test-vms)
    - [The FreeBSD container disk](#the-freebsd-container-disk)
  - [Download a VM image](#download-a-vm-image)
  - [Add PCIe passthrough devices](#add-pcie-passthrough-devices)
  - [Access the Rook Ceph dashboard](#access-the-rook-ceph-dashboard)
  - [Access the Longhorn dashboard](#access-the-longhorn-dashboard)
  - [Upload a new KubeVirt cloud image](#upload-a-new-kubevirt-cloud-image)
  - [Query the KubeVirt version](#query-the-kubevirt-version)
  - [Update KubeVirt](#update-kubevirt)
  - [Run virsh in a virt-launcher pod](#run-virsh-in-a-virt-launcher-pod)
  - [Run an Ansible playbook inside a KubeVirt VM](#run-an-ansible-playbook-inside-a-kubevirt-vm)
  - [Drive a test VM step by step](#drive-a-test-vm-step-by-step)
- [Roadmap](#roadmap)

## Architecture

The goal is to build and test a kernel on demand, triggered by a single CI
workflow that defines the exact kernel, the test to run and the physical devices
to run it on. To use the hardware efficiently, several different kernel test
workloads share the same pool of nodes, scheduled by Kubernetes.

A pre-registered self-hosted GitHub runner VM cannot simply pick up a workflow
and install or reboot into a new kernel: it would lose its connection to GitHub
and fail the workflow. Nested VMs would work around this but waste resources.
Instead, each job provisions a fresh KubeVirt VM on demand, boots the requested
kernel inside it, runs the test, and tears the VM down afterwards.

The following diagram illustrates the architecture:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./doc/blktests-ci-architecture-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="./doc/blktests-ci-architecture-light.png">
  <img alt="blktests-ci architecture" src="./doc/blktests-ci-architecture-light.png">
</picture>

## Getting started

> [!WARNING]
> These playbooks are not production ready. Proceed with caution and expect the
> worst.

The setup was tested on a three-node cluster of Dell R6525 machines running
Ubuntu 22.04 (deployed via MAAS), connected with NVIDIA Mellanox ConnectX-6 Dx
SmartNICs and populated with several different NVMe SSDs for testing. Each node
has a 2 TB boot drive that also holds non-critical cluster storage.

A Linux distribution must already be installed on each node before you start.
Installing the bare-metal OS is out of scope for this project; tools such as
MAAS or Proxmox can handle it.

### Install workstation dependencies

Install the following on the machine you will orchestrate the cluster from
(referred to as the *workstation* throughout this guide):

- Python 3 and pip
- Ansible
- Docker (or Podman with podman-docker)
- kubectl
- helm
- virtctl (the version must match the KubeVirt version in `variables.yaml`; see
  the [official release](https://kubevirt.io/user-guide/user_workloads/virtctl_client_tool/))

The workstation needs network access to the cluster nodes.

### Configure variables and secrets

Review the entries in `variables.yaml`, then create the encrypted secrets file
and set the secret variables listed at the end of `variables.yaml`:

```
ansible-vault create secrets.enc
```

Do not commit `secrets.enc`. Edit it later with `ansible-vault edit secrets.enc`;
re-running the playbooks alone is not enough to change a secret value.

The `kubeconfig` entry at the top of `variables.yaml` selects which cluster the
playbooks and `redeploy.py` act on. It defaults to `~/.kube/config`; leave it as
is for a single cluster. See
[Connect kubectl to your workstation](#connect-kubectl-to-your-workstation) and
[Running staging and prod side by side](#running-staging-and-prod-side-by-side).

Copy the inventory template and fill in your node IPs:

```
cp k8s-inventory-template.yaml k8s-inventory.yaml
```

### Declare PCIe passthrough devices

The set of PCIe devices that KubeVirt VMs may use is declared once, in
`pciHostDevices` in
`playbooks/roles/k8s-install-kubevirt/tasks/kubevirt-config.yaml`. That list is
the single source of truth. The `configure-physical-k8s-cluster-node` play reads
it and binds every listed device to the `vfio-pci` driver on each node at boot,
by deriving a `vfio-pci.ids=...` kernel argument from it (together with the IOMMU
arguments for the node's CPU vendor). You do not edit the bootloader by hand.

Any vfio IDs already present on a node's running kernel command line are merged
in rather than overwritten, so manual or legacy entries and non-KubeVirt
passthrough devices survive. New devices only take effect after the node is
rebooted, so plan a reboot whenever you change `pciHostDevices`.

To add a device after the initial setup, see
[Add PCIe passthrough devices](#add-pcie-passthrough-devices).

### Install Kubernetes (k3s) on the nodes

Deploy a [k3s cluster](https://docs.k3s.io/quick-start) on the nodes.

On the first node:
```
#https://docs.k3s.io/datastore/ha-embedded
ufw disable
curl -sfL https://get.k3s.io | sh -s - server --nonroot-devices --cluster-init
cat /var/lib/rancher/k3s/server/node-token
```

On every other node:
```
ufw disable
# K3S_TOKEN can be found on the first node at /var/lib/rancher/k3s/server/node-token
curl -sfL https://get.k3s.io | K3S_TOKEN=<secret from first node> sh -s - server --nonroot-devices --server https://<ip or hostname of first node>:6443
```

The `--nonroot-devices` flag is required because Longhorn is later deployed on
the bare-metal cluster. It sets `device_ownership_from_security_context` in
containerd (see https://github.com/k3s-io/k3s/issues/11168).

### Install Kubernetes (kind) on ppc64le nodes

[k3s](https://k3s.io) does not publish ppc64le releases. On IBM Power (`ppc64le`)
nodes, use [kind](https://kind.sigs.k8s.io) with the
[`quay.io/powercloud/kind-node`](https://quay.io/repository/powercloud/kind-node)
ppc64le node image instead.

Install `kind` and `kubectl` on the node:
```
curl -Lo /usr/local/bin/kind https://kind.sigs.k8s.io/dl/latest/kind-linux-ppc64le
chmod +x /usr/local/bin/kind

curl -Lo /usr/local/bin/kubectl "https://dl.k8s.io/release/$(curl -sL https://dl.k8s.io/release/stable.txt)/bin/linux/ppc64le/kubectl"
chmod +x /usr/local/bin/kubectl
```

Create a cluster config (`kind-config.yaml`). Pass `/dev/vfio` and the NVMe
storage mount into every node that will run KubeVirt VMs with PCIe passthrough:
```yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
name: kubevirt-ppc64le
nodes:
  - role: control-plane
    image: quay.io/powercloud/kind-node:v1.33.1
    extraMounts:
      - hostPath: /mnt/nvme1
        containerPath: /mnt/nvme1
      - hostPath: /dev/vfio
        containerPath: /dev/vfio
  - role: worker
    image: quay.io/powercloud/kind-node:v1.33.1
    extraMounts:
      - hostPath: /mnt/nvme1
        containerPath: /mnt/nvme1
      - hostPath: /dev/vfio
        containerPath: /dev/vfio
  - role: worker
    image: quay.io/powercloud/kind-node:v1.33.1
    extraMounts:
      - hostPath: /mnt/nvme1
        containerPath: /mnt/nvme1
      - hostPath: /dev/vfio
        containerPath: /dev/vfio
```

Create the cluster:
```
kind create cluster --config kind-config.yaml
```

After creation, set `inotify` limits inside each node container (required for
KubeVirt) and allow pod-to-pod traffic across nodes:
```
for node in $(kind get nodes --name kubevirt-ppc64le); do
  docker exec "$node" sysctl -w fs.inotify.max_user_instances=8192
  docker exec "$node" sysctl -w fs.inotify.max_user_watches=1048576
  docker exec "$node" sysctl -w fs.inotify.max_queued_events=16384
done

# Allow pod network traffic across kind node containers
iptables -I FORWARD 1 -s 10.244.0.0/16 -j ACCEPT
iptables -I FORWARD 2 -d 10.244.0.0/16 -j ACCEPT
```

Configure each node to trust the in-cluster private registry over HTTP:
```
REGISTRY_IP=$(docker inspect -f '{{range.NetworkSettings.Networks}}{{.IPAddress}}{{end}}' kubevirt-ppc64le-control-plane)
for node in $(kind get nodes --name kubevirt-ppc64le); do
  docker exec "$node" mkdir -p /etc/containerd/certs.d/${REGISTRY_IP}:32000
  docker exec "$node" bash -c "cat > /etc/containerd/certs.d/${REGISTRY_IP}:32000/hosts.toml <<EOF
server = \"http://${REGISTRY_IP}:32000\"
[host.\"http://${REGISTRY_IP}:32000\"]
  capabilities = [\"pull\", \"resolve\", \"push\"]
  skip_verify = true
EOF"
done
```

Copy the kubeconfig to your workstation:
```
kind get kubeconfig --name kubevirt-ppc64le > ~/.kube/config-ppc64le
```

Set `kubeconfig: ~/.kube/config-ppc64le` in `variables.yaml` and proceed with
[Install the Kubernetes CI requirements](#install-the-kubernetes-ci-requirements).

> **Note:** Longhorn has no ppc64le container images. Use the `nvme-local`
> StorageClass (a `kubernetes.io/no-provisioner` hostPath class backed by a
> local NVMe mount) instead. This is configured automatically by the playbooks
> when `storage_class: nvme-local` is set in `variables.yaml`.

### Connect kubectl to your workstation

Copy `/etc/rancher/k3s/k3s.yaml` from one of the cluster nodes to
`~/.kube/config` on your workstation and replace `127.0.0.1` with the cluster
node IP.

Verify the connection:
```
kubectl get nodes
```

Every playbook and `redeploy.py` reads the `kubeconfig` variable from
`variables.yaml` to decide which cluster to act on, and exports it as
`KUBECONFIG` (for `kubectl`/`helm`/`virtctl`) and `K8S_AUTH_KUBECONFIG` (for the
`kubernetes.core` Ansible modules) while they run. It defaults to the standard
`~/.kube/config`, so a single-cluster setup needs no change. To drive more than
one cluster from the same workstation, keep a separate kubeconfig per cluster
(for example `~/.kube/config-prod` and `~/.kube/config-staging`) and set
`kubeconfig` accordingly; see
[Running staging and prod side by side](#running-staging-and-prod-side-by-side).

### Install the Kubernetes CI requirements

Install the CI components provided by this project. Run this from the root of the
repository on your workstation:

```
ansible-playbook -i k8s-inventory.yaml playbooks/install-k8s-requirements.yaml --ask-vault-pass --ask-become-pass
```

Pass `-e install_kpd=false` to install everything except kpd, for example when
the cluster's kpd GitHub App is not set up yet.

Among other components, this deploys the in-cluster CI binary cache (see
[CI binary cache](#ci-binary-cache)), which serves version-matched `kubectl`,
`virtctl` and `logcli` to the runner jobs.

### Allow the workstation to use the private registry

The installation configures the nodes' k3s registry mirror. Operator image
publishing uses `ci/publish-image.py` with an explicitly selected kubeconfig,
cluster administration access and a local Linux Docker daemon with Buildx.
For example, build and publish the workload service from its source directory:

```sh
KUBECONFIG=/path/to/deployment.kubeconfig \
  python3 ci/publish-image.py ci-workload-broker -- ci/workload-broker
```

The helper prints the published manifest digest on stdout. Build progress goes
to stderr. The Ansible image tasks use this helper and deploy the returned
digest. CI Jobs publish kernel artifacts through the registry service.

See [Use the private container registry](#use-the-private-container-registry) for
how to reference these images from Kubernetes workloads and CI Jobs.

## Optional components

### Corporate proxy (mitmproxy)

If your cluster sits behind a corporate TLS-inspecting firewall, set
`corporate_ca_cert_path` in `variables.yaml` to the path of the corporate CA
certificate PEM file on the workstation. When this variable is defined, the
`install-k8s-requirements.yaml` playbook will:

1. Deploy mitmproxy as an in-cluster HTTPS proxy
   (`mitmproxy.mitmproxy.svc.cluster.local:8080`).
2. Generate a mitmproxy CA certificate and distribute it (via ConfigMap) to all
   ARC runners, KubeVirt VMs and the kernel-builder CronJob.
3. Configure proxy environment variables so all CI traffic is routed through
   mitmproxy, which handles upstream TLS verification using the corporate CA.

The deployment playbook forwards the proxy build args and, when configured,
the corporate CA while building `Dockerfile.linux-kernel-builder`. For a manual
builder image build, pass the proxy args:

```bash
docker build \
  --build-arg http_proxy \
  --build-arg https_proxy \
  --build-arg no_proxy \
  -f Dockerfile.linux-kernel-builder \
  ...
```

When `corporate_ca_cert_path` is defined, also pass:

```bash
--build-arg EXTRA_CA_CERT="$(cat "$corporate_ca_cert_path")"
```

`Dockerfile.linux-kernel-containerdisk` remains available for legacy and manual
builds.

No SSL verification is disabled anywhere; the mitmproxy CA certificate is
installed into the trust store of every component that needs it.

### Kernel Patches Daemon (kpd)

[kernel-patches-daemon](https://github.com/linux-blktests/kernel-patches-daemon/tree/blktests)
(kpd) watches patchwork for new series sent to a kernel mailing list, applies
them on top of a GitHub repository and opens pull requests that trigger CI
workflows.

One kpd *instance* covers one mailing list feeding one fork. Instances are
declared in `kpd_instances` in `variables.yaml` and each is deployed as
`kpd-<name>` in the `kernel-patches-daemon` namespace, all sharing one image.
See [Running several kpd instances](#running-several-kpd-instances).

kpd is deployed automatically when `kpd_github_app_id` is defined in
`secrets.enc`. To enable it:

1. **Create a GitHub App.** In your organisation's GitHub settings, go to
   Developer settings -> GitHub Apps -> New GitHub App.
   - Pick a name; this becomes the PR bot's username.
   - Set the Homepage URL to your org's GitHub page.
   - Deactivate Webhooks.
   - Select these Repository permissions:
     - Contents: Read and write
     - Issues: Read and write
     - Pull requests: Read and write
     - Workflows: Read and write
   - Click "Create GitHub App".
   - Note the App ID for the `kpd_github_app_id` secret.
   - Scroll down, generate and note the private key for the
     `kpd_github_app_private_key` secret.
   - In the left menu hit "Install App" and click "Install" for the organisation
     you want to use.
   - Select repository access for `kpd_lock_repo` and the `target_repo` of every
     entry in `kpd_instances`. One App serves all instances.
   - Note the installation ID (last part of the URL) for
     `kpd_github_app_installation_id`.

2. **Create the lock repository** `linux-blktests/blktests-kpd-lock` (or
   whichever name is set in `kpd_lock_repo` in `variables.yaml`). It is used for
   cross-cluster leader election. The GitHub App must have Contents read/write
   access to this repository. Initialize it with a README or leave it empty; the
   lock files are created automatically, including any leading directories in an
   instance's `lock_file`.

3. **Add the secrets** to `secrets.enc` via `ansible-vault edit secrets.enc`:
   ```yaml
   kpd_github_app_id: "<app-id>"
   kpd_github_app_installation_id: <installation-id>
   kpd_github_app_private_key: |
     -----BEGIN RSA PRIVATE KEY-----
     ...
     -----END RSA PRIVATE KEY-----
   kpd_patchwork_api_username: "<patchwork-username>"
   kpd_patchwork_api_token: "<patchwork-api-token>"
   ```

4. **Set `kpd_cluster_name`** in `variables.yaml` to a unique name for each
   cluster (e.g. `cluster-west`, `cluster-east`). This identifies the cluster in
   the leader-election lock.

5. **Enable email notifications** (optional), see
   [Email notifications](#email-notifications).

#### Cross-cluster leader election

Each kpd instance can be deployed across multiple disjoint Kubernetes clusters
with automatic active/passive failover. Only one cluster runs a given instance at
a time; the others stay on standby. Election happens per instance, so one cluster
can be active for `linux-block` while another is active for `linux-nvme`.

The leader election uses an instance's `lock_file` in the `kpd_lock_repo` GitHub
repository as a distributed lock:

- The active cluster writes its cluster name and a timestamp to the lock file
  through the GitHub Contents API. GitHub's SHA-based compare-and-swap prevents
  concurrent writers.
- A heartbeat updates the timestamp every `kpd_heartbeat_interval_seconds`
  (default 300 s).
- Standby instances poll the lock. If the timestamp is older than
  `kpd_lock_ttl_seconds` (default 1200 s), a standby attempts a takeover.
- On graceful shutdown the active instance deletes the lock file, so failover is
  immediate.

#### Running several kpd instances

Each entry of `kpd_instances` in `variables.yaml` takes these fields:

| Field | Meaning |
|---|---|
| `name` | Instance name, used for the Kubernetes object names. Lowercase alphanumerics and dashes. |
| `patchwork_project` | Patchwork project `link_name`, e.g. `linux-block`. |
| `patchwork_project_id` | Numeric project id used in the search pattern. |
| `target_repo` | Fork that series are applied to and pull requests opened against. |
| `ci_repo`, `ci_branch` | Branch holding the workflow files merged into every series branch. |
| `lock_file` | Leader-election lock inside `kpd_lock_repo`, one per instance. |
| `branches` | Pull request base branches, each with the `upstream` tree and `upstream_branch` it tracks. kpd derives `<branch>_base` and `series/<id>=><branch>` from each key. |
| `tag_to_branch_mapping` | Patchwork tag to base branches, `__DEFAULT__` for the untagged case. Declaration order is significant: kpd takes the first tag the series carries. |
| `lookback` | Optional. Days of patchwork history to scan, 7 by default. |
| `active` | Optional. Per-instance override of `kpd_active`. |

Add an entry and re-run `install-k8s-requirements.yaml`, or `redeploy.py`, the
same way as for any other change. Every declared instance is deployed, and the
image is built once per run no matter how many there are.

An instance is not useful on its own. It also needs:

- a runner scale set whose name matches the `runs-on` of the workflow, see
  [GitHub runner scale sets](#github-runner-scale-sets),
- a branch in `ci_repo` holding that workflow, referenced by its `ci_branch`.

Nothing has to change in the daemon itself. The generated `kpd.json` pins
`log_extractor` to `blktests` for every instance, which is what teaches kpd to
read the `KPD:` markers the workflow prints, so a new mailing list needs no
patch there.

Because `kpd_instances` decides which lists are watched and where the results
land, it is deliberately the same on every cluster. `kubeconfig`,
`kpd_cluster_name` and `kpd_active` are the per-cluster knobs.

Each instance holds its own lock file inside `kpd_lock_repo`, and the playbook
refuses to deploy a list where two instances share one `lock_file`. That case is
otherwise undetectable at runtime: the loser stays in standby forever and picks
up no series, with nothing in its log to say it is misconfigured.

The inverse mistake is worse and the playbook cannot catch it. Giving two
clusters that run the *same* instance different paths makes both of them active,
and they then race to force-push the same `series/*` branches. When changing a
`lock_file`, roll every cluster of that instance over in the same window.

Inspect what is running:
```
kubectl get deploy,pod -n kernel-patches-daemon -l app=kpd
kubectl logs -n kernel-patches-daemon -l kpd-instance=linux-block -f
```
The wrapper logs its instance name, lock file and lock decisions on startup, so
the first lines of a pod's log say whether it went active or standby and why.

#### Email notifications

kpd mails a report when a pull request switches between passing and failing.
It is off until `kpd_smtp_host` is set, and it is configured per instance, so
each mailing list reports to the people who look after it.

Everything lives in `secrets.enc`, because `variables.yaml` is committed to a
public repository and recipient addresses do not belong there. Add the relay
plus one entry per instance, keyed by its `name` in `kpd_instances`. An instance
with no entry sends no mail at all:

```yaml
kpd_smtp_host: "mailrelay.example.com"
kpd_smtp_instances:
  linux-nvme:
    from: "maintainer@example.com"
    to: ["maintainer@example.com"]
    cc: ["someone-else@example.com"]
```

Optional per entry: `submitter_allowlist` (regexes; matching patch submitters
are added to `to`), `ignore_allowlist` (mail *every* submitter, which reaches
people outside your organisation), and `report_success` (mail on pass as well
as fail, off by default).

Optional and deployment-wide: `kpd_smtp_tls` (default true, use `false` for a
plain relay), `kpd_smtp_user` and `kpd_smtp_pass` for an authenticating relay,
and `kpd_smtp_http_proxy`.

**There is no port setting.** kpd sends by invoking `curl` against
`smtp://<host>` or `smtps://<host>` and never appends a port, so a `port` key
is parsed and then ignored. Put a non-default port in `kpd_smtp_host` as
`host:port`.

**The image has to provide `curl`.** kpd sends by exec'ing it, since it is the
only client that speaks SMTP through an HTTP proxy, so `kpd_image_branch` must
point at a branch whose Dockerfile installs it. Without it the send raises an
uncaught `FileNotFoundError` that aborts the sync cycle, and because the
pass/fail label is applied *before* the mail is attempted, the next cycle sees
the label and never retries: the notification is lost rather than delayed.

#### Manual override

Set `kpd_active: false` in `variables.yaml` (or uncomment the existing line) to
force a cluster into permanent standby regardless of the lock state. This is
useful during maintenance. A single instance can be parked instead by setting
`active: "false"` on its `kpd_instances` entry. Re-run the playbook after
changing either value.

## GitHub runner scale sets

The second main feature of this project is spawning GitHub Actions runner scale
sets, following the [architecture](#architecture) above, for different GitHub
projects.

ARC (Actions Runner Controller) authenticates against the GitHub API with a
GitHub App (see the
[GitHub docs](https://docs.github.com/en/actions/how-tos/manage-runners/use-actions-runner-controller/authenticate-to-the-api)).
Personal access tokens are not supported. The role refuses them, also when an
existing `github-config-secret` holds one. The playbook prompts for the App
credentials:

| Provide | Result |
|---------|--------|
| GitHub App ID + Installation ID + private key path | GitHub App auth |
| Nothing (leave all auth fields empty) | Reuses the existing `github-config-secret` in the namespace (useful for redeploying) |

### GitHub App authentication

A runner scale set registers either with an organization or with a single
repository. The scope decides which permissions the App needs:

| `github_config_url` | Scope | App permissions |
|---------------------|-------|-----------------|
| `https://github.com/<org>` | Organization (recommended) | Metadata: Read-only, Self-hosted runners (organization): Read and write |
| `https://github.com/<owner>/<repo>` | Repository | Additionally Administration: Read and write |

Administration also lets the App key change the repository's settings, so
prefer the organization scope. A repository in a personal account can only use
the repository scope. Without Administration at repository scope, the ARC
controller logs `403 Forbidden ... Resource not accessible by integration` for
`POST /repos/<owner>/<repo>/actions/runners/registration-token`, no listener pod
starts, and GitHub shows the runner scale set as offline.

1. **Create a GitHub App** owned by your organisation. In your organisation's
   GitHub settings, go to Developer settings -> GitHub Apps -> New GitHub App.
   - Set the Homepage URL to
     `https://github.com/actions/actions-runner-controller`.
   - Deactivate Webhooks.
   - Under Repository permissions select:
     - Metadata: Read-only
     - Administration: Read and write, only for the repository scope
   - Under Organization permissions select:
     - Self-hosted runners: Read and write
   - Click "Create GitHub App".
   - Note the App ID (you are prompted for it when running the playbook).
   - Scroll down, generate a private key and save the `.pem` file (you are
     prompted for its path).

2. **Install the App** on your organisation. In the left menu hit "Install App"
   and click "Install" for the organisation. Under "Repository access" select the
   repositories that the runner scale sets should serve (for the repository
   scope, the repos used as `github_config_url`). Note the installation ID (last
   number in the URL).

When running the playbook you are prompted for the App ID, Installation ID and
the path to the `.pem` private key file.

Runner App credentials stay in the runner-set namespace. Each job's VMs use
its assigned `ci-vm-<runner-pod-uid>` namespace.

### Runner group for organization runner sets

An organization runner scale set joins the organization's Default runner group.
That group serves only private repositories until you change it. In the
organization's Settings -> Actions -> Runner groups -> Default:

- Allow public repositories if a public repository should use the runners.
- Under Repository access, choose "Selected repositories" and add only the
  repositories that should run jobs on the cluster.

### Repository configuration

Configuration required on the GitHub repository that uses the self-hosted runner
scale set (Repo -> Settings -> Actions -> General):

- Optionally restrict who may run Actions, under Actions permissions.
- Prevent PRs from running code on the self-hosted runner before approval: enable
  "Require approval for all outside collaborators".
- Set the default `GITHUB_TOKEN` permissions to "Read repository content and
  packages permissions". Review permissions explicitly requested by workflows
  separately.
- Prevent Actions from creating or approving pull requests: disable "Allow GitHub
  Actions to create and approve pull requests".
- In reviews, watch for code injection and secret leaks in workflows (see
  [security hardening for GitHub Actions](https://docs.github.com/en/actions/security-guides/security-hardening-for-github-actions)).

### Running the playbook

Run the following in the root of the repository and answer the prompts:
```
ansible-playbook -i k8s-inventory.yaml playbooks/setup-github-runner-scale-set.yaml
```

The playbook prompts for the runner set name, the organization or repository
URL and the GitHub App credentials. Leave all three App fields empty to reuse
the existing `github-config-secret` (e.g. when redeploying a runner scale set
with updated configuration).

The runner scale set `arc-vm-<runner-set-name>` should now appear under
Settings -> Actions -> Runners of the organization or repository. Workflows
select it with `runs-on: arc-vm-<runner-set-name>`.

The playbook asks which GitHub runner group to use. Leave it empty to keep an
existing set's group or put a new set in the default group. Create the group in
the organization first. Its repository access controls which repositories may
use the set, and public repositories can use it only if the group allows public
repositories. `redeploy.py` preserves the group.

### Debugging

- ARC listeners: `kubectl get pods -n arc-systems`
- ARC pods of a runner set: `kubectl get pods -n gh-runner-<runner-set-name>`
- VMs: `kubectl get vmi --all-namespaces`
- Workload namespaces of a runner set:
  `kubectl get ns -l ci.blktests.io/source-namespace=gh-runner-<runner-set-name>`
- VMs of one job: `kubectl get vm,vmi -n ci-vm-<runner-pod-uid>`

### Deleting a runner scale set

```
helm delete arc-vm-<runner-set-name> -n gh-runner-<runner-set-name>
kubectl delete secret github-config-secret -n gh-runner-<runner-set-name>
#Double check that everything is deleted:
kubectl api-resources --verbs=list --namespaced -o name  | xargs -n 1 kubectl get --show-kind --ignore-not-found -n gh-runner-<runner-set-name>
kubectl delete ns gh-runner-<runner-set-name> gh-runner-<runner-set-name>-vm gh-runner-<runner-set-name>-build
kubectl delete clusterrole,clusterrolebinding kubevirt-actions-runner-node-reader-<runner-set-name>
kubectl delete rolebinding kernel-image-digests-reader-gh-runner-<runner-set-name> -n gh-runner-kernel-builder
```

## GitLab runners

As an alternative to the GitHub ARC path above, the same on-demand KubeVirt
architecture can be driven from a (self-managed) GitLab instance. This is
implemented in parallel and does not affect the GitHub path: instead of the
Actions Runner Controller, it deploys the official GitLab Runner with the
Kubernetes executor, which provisions one ephemeral job pod per CI/CD job.
The workload service assigns each job its own VM and build namespaces.

The relevant variables live under the `#gitlab-runner` section of
`variables.yaml` (chart version, concurrency and the runner image name).

### Create a runner and obtain its token

GitLab 16+ uses runner authentication tokens (the legacy registration-token
workflow was removed in GitLab 18.0). Runner tags are configured in the UI when
the runner is created, not in the deployment (see the
[GitLab docs](https://docs.gitlab.com/ci/runners/runners_scope/#create-an-instance-runner-with-a-runner-authentication-token)):

1. In GitLab, go to your project (or group/instance) ->
   Settings -> Build (or CI/CD) -> Runners -> New runner.
2. Set the tags. Use the tags the playbook prints for your cluster; these are
   `kubevirt` plus one tag per PCI device that is both permitted by the KubeVirt
   CR and allocatable on a node (e.g. `nvme-wdc-zn540`).
3. Leave "Run untagged jobs" disabled so only `tags:`-matched jobs land on this
   runner.
4. Optionally lock the runner to the project and protect it.
5. Click "Create runner" and copy the runner authentication token (prefixed
   `glrt-`). You are prompted for it when running the playbook.

### Repository configuration

The runners support untrusted workflow steps. Select the projects allowed to
use the runner and configure repository permissions separately:

- Settings -> CI/CD -> Runners: only expose this runner to the intended
  project(s).
- Settings -> CI/CD -> General pipelines: require approval or restrict pipelines
  for merge requests from forks.
- Review `.gitlab-ci.yml` changes for code injection and secret leaks, the same
  way you would review GitHub workflows.

### Running the playbook

Run the following in the root of the repository and answer the prompts:
```
ansible-playbook -i k8s-inventory.yaml playbooks/setup-gitlab-runner-scale-set.yaml
```

The playbook prompts for the runner set name (the namespace becomes
`gl-runner-<name>`), the GitLab instance URL and the runner authentication token.
Leave the token empty to reuse the existing `gitlab-runner-secret` (e.g. when
redeploying with updated configuration). It also builds and pushes the
`kubevirt-runner` job image to the local registry.

The runner should now appear under your project's
Settings -> CI/CD -> Runners as online.

### Using the runner in a pipeline

Include the reusable KubeVirt CI template (the GitLab counterpart of the
`kubevirt-action` composite action) from the consuming project's `.gitlab-ci.yml`
and extend the hidden `.kubevirt` job:

```yaml
include:
  - remote: 'https://raw.githubusercontent.com/linux-blktests/blktests-ci/main/ci/gitlab/kubevirt.gitlab-ci.yml'

blktests:
  extends: .kubevirt
  tags: [kubevirt, nvme-wdc-zn540]
  variables:
    KUBEVIRT_KERNEL_VERSION: "6.18.0"
    KUBEVIRT_HOST_DEVICES: "nvme-wdc-zn540,nvme-wdc-zn540"
    KUBEVIRT_ARTIFACT_UPLOAD_DIR: "results"
    KUBEVIRT_RUN_CMDS: |
      cd blktests && ./check block
```

Test results, dmesg logs and kernel artifacts are exposed as job `artifacts:`.

### Debugging

The runner manager and job pods live in the `gl-runner-<name>` namespace:
- Pods: `kubectl get pods -n gl-runner-<name>`
- VMs: `kubectl get vmi --all-namespaces`

### Deleting a GitLab runner

```
helm delete gitlab-runner-<name> -n gl-runner-<name>
kubectl delete secret gitlab-runner-secret -n gl-runner-<name>
#Double check that everything is deleted:
kubectl api-resources --verbs=list --namespaced -o name | xargs -n 1 kubectl get --show-kind --ignore-not-found -n gl-runner-<name>
kubectl delete ns gl-runner-<name>
```
Also delete the runner in the GitLab UI (Settings -> CI/CD -> Runners).

## Redeploying a new version

Once a cluster is up, `redeploy.py` rolls out a new version of this repository
onto it. Run it from the repository root on the workstation, after pulling the
latest changes and with `variables.yaml`, `secrets.enc` and `k8s-inventory.yaml`
in place. It acts on the cluster named by the `kubeconfig` variable in
`variables.yaml` (override with `--kubeconfig`), using it for its own
`kubectl`/`helm` calls and forwarding it to the playbooks. It performs two
steps:

1. Re-runs `playbooks/install-k8s-requirements.yaml` to refresh the
   cluster-wide components.
2. Redeploys every runner scale set that already exists on the cluster, with no
   manual configuration: the runner name and the GitHub/GitLab config URL are
   read back from the cluster (GitHub ARC and GitLab are both handled) and the
   existing auth secret is reused.

> [!WARNING]
> This terminates active runs. Before redeploying, every discovered scale set is
> `helm uninstall`ed (which removes the ARC listener / GitLab runner manager so
> no new job is accepted) and the KubeVirt VMs those jobs spawned are deleted;
> in-flight jobs fail. The scale sets are recreated only at the end, which lifts
> the freeze.

Before anything is torn down, the script prints and writes an overview of the
currently deployed scale sets (name, URL and the exact by-hand redeploy command
for each) to a git-ignored, timestamped `redeploy-scale-sets-<timestamp>.log`.
Each run writes its own file (existing manifests are never overwritten), so a
hard failure always leaves a recovery manifest behind.

Before redeploying make sure that the ssh key accessing the k3s nodes is added
to the session: 
```
eval `ssh-agent`
ssh-add <KEY>
```

Preview without changing anything:
```
python3 redeploy.py --dry-run
```

Redeploy (asks for confirmation, then once for the vault and sudo passwords):
```
python3 redeploy.py
```

If a run fails partway (e.g. the SSH key was not loaded into the agent when
`install-k8s-requirements.yaml` ran), fix the problem and resume from the
manifest that run wrote, instead of re-discovering from the cluster (reload does
not terminate anything):
```
python3 redeploy.py --from-log redeploy-scale-sets-<timestamp>.log
```

Useful flags:
```
--kubeconfig PATH           # target cluster's kubeconfig (default: from variables.yaml)
--from-log FILE             # reload+redeploy the scale sets from a saved manifest
--no-become-password        # nodes have passwordless sudo; do not prompt for it
--vault-password-file FILE  # read the ansible-vault password from a file
--skip-ssh-check            # skip the "is an ssh-agent key loaded?" preflight
--skip-install-requirements # only (terminate and) redeploy the runner scale sets
--kinds github              # limit to github or gitlab (default: both)
-y, --yes                   # do not ask for confirmation
```

## Running staging and prod side by side

Because the target cluster is selected entirely by the `kubeconfig` variable,
one workstation can drive several clusters at once by checking the repository
out into one [git worktree](https://git-scm.com/docs/git-worktree) per cluster,
each on its own branch with its own `kubeconfig`.

Keep one kubeconfig file per cluster on the workstation, for example
`~/.kube/config-prod` and `~/.kube/config-staging` (copy each from the
respective cluster's `/etc/rancher/k3s/k3s.yaml`, as in
[Connect kubectl to your workstation](#connect-kubectl-to-your-workstation)).

Create a worktree and branch per cluster:
```
# from an existing checkout
git worktree add ../blktests-ci-prod    -b prod
git worktree add ../blktests-ci-staging -b staging
```

In each worktree, set `kubeconfig` in `variables.yaml` to that cluster's file
and commit it on the worktree's branch (the `kubeconfig` line is the only
intended difference between the branches):
```
# in ../blktests-ci-prod (branch: prod)
kubeconfig: "~/.kube/config-prod"

# in ../blktests-ci-staging (branch: staging)
kubeconfig: "~/.kube/config-staging"
```

`secrets.enc` and `k8s-inventory.yaml` are git-ignored and therefore not shared
between worktrees, so give each worktree its own copy of both, pointed at that
cluster's nodes and secrets.

The workstation-side scratch directory (`ansible_tmp_dir`, where the playbooks
stage rendered manifests, downloaded release YAMLs and git checkouts) is derived
from `kubeconfig`, so each cluster gets its own (e.g. `~/tmp-ansible-config-prod`
vs `~/tmp-ansible-config-staging`). This keeps a staging run from reapplying a
prod run's staged files, or leaking one cluster's Longhorn UI credentials to the
other. Override `ansible_tmp_dir` in `variables.yaml` to pin an explicit path.

From then on, every command run inside a worktree acts only on that worktree's
cluster; the two never cross. Run the playbooks or `redeploy.py` from the
matching directory:
```
cd ../blktests-ci-staging && python3 redeploy.py   # acts on staging
cd ../blktests-ci-prod    && python3 redeploy.py   # acts on prod
```

To point a single command at another cluster without switching worktrees,
override the kubeconfig explicitly (this wins over `variables.yaml`):
```
ansible-playbook -i k8s-inventory.yaml playbooks/install-k8s-requirements.yaml \
  -e kubeconfig=~/.kube/config-staging --ask-vault-pass --ask-become-pass
python3 redeploy.py --kubeconfig ~/.kube/config-staging
```

For ad-hoc `kubectl`/`helm`/`virtctl` against a specific cluster, point the tool
at the file directly. `--kubeconfig` wins over the `KUBECONFIG` environment
variable, which wins over the default `~/.kube/config`:
```
kubectl --kubeconfig ~/.kube/config-staging get nodes  # per command, via flag
KUBECONFIG=~/.kube/config-staging kubectl get nodes     # per command, via env var
export KUBECONFIG=~/.kube/config-staging                # for the whole shell session
```

## Operations and reference

### CI binary cache

The KubeVirt runner jobs need `kubectl`, `virtctl` and `logcli`. Instead of
downloading these from the internet on every job, they are cached in the cluster
and served over HTTP from the `ci-tools` namespace (deployed by the
`k8s-install-ci-binary-cache` role as part of `install-k8s-requirements.yaml`).

The cache is backed by a Longhorn volume and kept correct by a CronJob that
queries the live cluster and re-downloads a binary only when its version drifts:
`kubectl` is matched to the Kubernetes server version, `virtctl` to the observed
KubeVirt version, and `logcli` to the pinned `logcli_version` in `variables.yaml`.
The KubeVirt entrypoint fetches the binaries from
`http://ci-bin-cache.ci-tools.svc.cluster.local` (covered by the runner pods'
`NO_PROXY`, so mitmproxy is bypassed) and only falls back to a direct internet
download if the cache is unreachable.

Inspect or force-refresh the cache:
```
# Currently cached versions and binaries
kubectl exec -n ci-tools deploy/ci-bin-cache -- sh -c 'cat /usr/share/nginx/html/versions.json; ls -l /usr/share/nginx/html'
# Trigger an out-of-schedule reconcile
kubectl create job -n ci-tools --from=cronjob/ci-bin-cache-updater ci-bin-cache-manual
kubectl logs -n ci-tools job/ci-bin-cache-manual
```

### Access logs via Grafana Loki

On your workstation, fetch the admin password (change it on first login) and
forward the Grafana port:
```
kubectl get secret --namespace logging grafana -o jsonpath="{.data.admin-password}" | base64 --decode | xargs
kubectl port-forward service/grafana 3000:80 -n logging
```
Then open the dashboard at http://localhost:3000/.

Query logs through the Explore view with the Loki data source, or in Drilldown.

### Kernel builds

GitHub runner pods do not run a local container daemon. The
`kernel-build-action` creates an unprivileged Kubernetes Job in
`ci-build-<runner-pod-uid>`, a namespace enforced with Pod Security `restricted`.
Its CPU and memory defaults, pod limit and ephemeral-storage request/limit are
configured by the `kernel_build_*` variables in `variables.yaml`. The current
ephemeral-storage request is 40Gi, rounded up from a local non-root build of
`torvalds/linux master` (31G peak `/work` usage); the limit is 80Gi.

The Job mounts `kernel-build-job.sh`, `build-kernel.sh`,
`get-base-kernel-artifacts.sh` and `registry.sh` from the checked-out
`blktests-ci` repository at run time. Script changes therefore do not require a
cluster redeploy.

The action returns both a kernel version and the manifest digest.
`kubevirt-action` boots a custom kernel only by digest. Pass
`kernel_image_digest` from `kernel-build-action`.

`kernel_version` alone works only for tags that the nightly build publishes,
such as `linus-master`. The nightly CronJob records their digests in ConfigMap
`kernel-image-digests` in `gh-runner-kernel-builder`, and only that CronJob may
change it. `kernel_tag_overwrite` cannot be `linus-master`.

Set `upload_artifacts: "false"` on `kubevirt-action` to skip test-artifact,
dmesg-log and kernel-artifact uploads, which are enabled by default.

```yaml
- name: Build kernel
  id: kernel
  uses: ./blktests-ci/.github/actions/kernel-build-action
  with:
    kernel_tree: ${{ env.KERNEL_TREE }}
    kernel_ref: ${{ env.KERNEL_REF }}

- name: Run in VM
  uses: ./blktests-ci/.github/actions/kubevirt-action
  with:
    kernel_version: ${{ steps.kernel.outputs.kernel_version }}
    kernel_image_digest: ${{ steps.kernel.outputs.kernel_image_digest }}
    run_cmds: ./contrib/run_ci https://github.com/linux-blktests/blktests-ci-conditions/raw/main
```

Workflow checkouts and runner deployments must use matching revisions of
`blktests-ci`. See the upgrade procedure below before switching an existing
deployment.

### Hardened ARC runner pods

Runner pods run as uid/gid 1001 in a restricted namespace, with `RuntimeDefault`
seccomp, no privilege escalation and all capabilities dropped. Workflow steps must
not use `sudo` on the runner; put root work in `run_cmds` inside the VM.

The weekly `.github/workflows/arc-runner-image.yml` workflow builds and pushes
`ci/arc/Dockerfile.actions-runner` to GHCR. ARC does not auto-update runners,
and GitHub stops sending jobs to a runner 30 days after a newer runner release.
GitHub also disables scheduled workflows after 60 days without repository
activity. Make the GHCR package public once in both the upstream repository and
each fork. `arc_runner_image` may pin a `:<runner-version>` tag instead of
`:latest`. On each repository, run the workflow on `main` and make its package
public before redeploying runner sets with the default image.

### Workload namespaces

GitHub and GitLab job pods obtain credentials from
`ci-workload-broker.ci-system.svc.cluster.local`. Their init container writes
`/ci/credentials/config` and the kubectl credential helper. Workflow steps use
that kubeconfig. The actions resolve their namespaces from the same session.
[The workload service sketch](./doc/ci-workload-broker.md) shows how the
service, the runner pods and these namespaces fit together.

Each runner pod has a separate workload identity and two namespaces:

```text
Runner pod
  |
  +-- ci-build-<pod-uid>   Kernel build Jobs and their configuration
  |
  +-- ci-vm-<pod-uid>      KubeVirt VMs, configuration and VM logs
```

Credentials refresh every ten minutes while the source pod is active.
The service collects namespaces after the source pod finishes or is removed,
when its runner set is paused, or when the configured session lifetime ends.
Collection runs every 30 seconds. The default lifetime is 24 hours, configurable
through `ci_workload_max_session_seconds` up to 48 hours.

By default, each job may run one build and two VMs, for example a target and a
host for blktests. Each VM's allowance is eight virtual CPUs and 16Gi of guest
memory. The supplied VM template uses four CPUs and 8Gi with explicit limits.
KubeVirt adds its own memory overhead. Change
`ci_workload_max_builds`, `ci_vm_max_instances`, `ci_vm_cpu_max` and
`ci_vm_memory_max` to adjust the envelope. Build deadlines default to three hours.
GitLab job pods support at most four regular containers, including the build
container and helper. Job containers run as uid/gid 1001.

#### Workload clients outside GitHub and GitLab

Pods in an existing namespace can get the same per-pod CI workload session as
runner pods. To register one:

1. Create the namespace and set Pod Security enforcement to `baseline` or
   `restricted`.
2. Make sure the workload service is current. If it predates labeled workload
   clients, run `playbooks/update-ci-isolation.yaml` once from this checkout.
   This installs the admission guard.
3. Run `playbooks/setup-workload-client.yaml` and answer its prompts. You can
   also supply the prompt values with `-e`:

   ```sh
   ansible-playbook -i k8s-inventory.yaml playbooks/setup-workload-client.yaml \
     -e '{"workload_client_namespace":"example-agents",
          "workload_client_vm_config_from":"gh-runner-example-vm",
          "workload_client_host_devices":{"nvme-wdc-zn540":1},
          "workload_client_max_session_seconds":3600}'
   ```

Registration also creates the `vm-verbs-build` ConfigMap. Its
`kernel-builder-image` key contains the digest-pinned image from the
kernel-builder CronJob. Rerun setup after a builder redeploy to refresh it.

Registration labels the namespace
`ci.blktests.io/workload-client: "true"`, which the broker trusts for client
access. The `ci-workload-client-label` ValidatingAdmissionPolicy allows only
the `system:masters` group to add or change this label, and prevents marking
`default`, `kube-*` or `ci-*` namespaces. Removing the label is allowed and
revokes the client's sessions.

The playbook prints the required service account, broker init image and command,
broker CA ConfigMap and mount path, credentials `emptyDir`, KUBECONFIG path,
identity namespace, session duration, host-device quota and build settings.
The client pod uses `serviceAccountName: kubevirt-actions-runner` with an
automounted token. Its init container uses the printed broker image and runs
`python3 /app/client.py init`. Mount one `emptyDir` at `/ci/credentials` in
both containers. Mount `ci-workload-broker-ca` at `/etc/ci-broker` in both
containers, and set `KUBECONFIG=/ci/credentials/config` in the client
container. Set `KERNEL_BUILDER_IMAGE` from key `kernel-builder-image` of
`vm-verbs-build`.

Client pods run kubevirt-action and kernel-build-action from a blktests-ci
checkout, as CI jobs do, so they pick up a blktests-ci update without a
redeploy. Check out the wanted revision in the pod, for example from an init
container, and run steps from a writable working directory, as in
[Drive a test VM step by step](#drive-a-test-vm-step-by-step). Both actions
find their templates in the checkout. A pod that mounts the action directories
elsewhere sets `TEMPLATES_DIR`, `KUBEVIRT_ACTION_DIR` and
`KERNEL_BUILD_TEMPLATES_DIR`.

The host-device answer `largest-node` sets each permitted model's
per-session quota to the highest `status.allocatable` count for that
resource on any one node when registration runs. This lets one VM
request all drives of a model held by the largest node. Rerun
`playbooks/setup-workload-client.yaml` after drives change so the quota
follows the inventory. A JSON mapping of models to counts is also
supported. Unlisted permitted devices get a quota of zero. All VMs in
one session share the quota in that session's VM namespace.

The broker creates each session's objects from the client namespace's
`ci-workload-settings` ConfigMap, with the broker's own permissions. Whoever
can change that ConfigMap controls the client's quota and session policy, so
allow only cluster operators to write ConfigMaps or RoleBindings in a client
namespace.

The broker removes a session when its pod ends, when its configured lifetime
expires, when `ci.blktests.io/accept-workloads=false` is set, or when the
workload-client label is removed. Revocation runs about every 30 seconds.
blktests-ci does not manage a NetworkPolicy for client namespaces, and
`redeploy.py` does not pause clients. Before a full redeploy, set
`ci.blktests.io/accept-workloads=false`. Rerun
`playbooks/setup-workload-client.yaml` with the same answers after the redeploy
to restore the client.

### Network isolation and shared ConfigMaps

Runner and workload namespaces use network policies. They allow DNS and public
IPv4 destinations, with private, loopback, link-local, reserved and cluster-node
addresses excluded. Runner pods also reach the Kubernetes API, workload service,
registry and CI binary cache. Build pods reach the registry. VM pods reach the
binary cache and accept connections from KubeVirt. When enabled, the proxy is
available on TCP 8080. VM console log collection uses the workload service.

For a private GitLab server, configure its destination CIDR and TCP ports in
`ci_runner_private_egress`. If traffic goes through mitmproxy, configure the
corresponding entries in `mitmproxy_private_egress` as well. For example:

```yaml
ci_runner_private_egress:
  - cidr: "192.0.2.10/32"  # Replace with the server's actual address.
    ports: [443]
```

Each VM namespace receives the shared VM configuration. Admission policies
preserve it and validate workload ownership and resource settings.

### Upgrade an existing deployment

Use the selected cluster's deployment checkout and kubeconfig.
`redeploy.py --dry-run --kubeconfig /path/to/deployment.kubeconfig` shows the
normal upgrade plan. The full redeploy pauses runner sets, terminates their
workloads, updates infrastructure and restores the sets. Its infrastructure
playbook also configures and restarts cluster nodes.

For an infrastructure update without node configuration:

1. Pause all affected runner sets and stop their active jobs.
2. Run `playbooks/update-ci-isolation.yaml` with the selected inventory and an
   explicit `-e kubeconfig=/path/to/deployment.kubeconfig`.
3. Redeploy the kernel builder and every GitHub and GitLab runner set using the
   updated setup playbooks. Their existing authentication Secrets can be reused.
4. Update consuming workflow checkouts to the same revision. Start a fresh trial
   job and verify kernel build, VM startup, artifacts, logs and cleanup before
   restoring normal CI traffic.

The standalone infrastructure playbook requires the existing k3s registry mirror.
Runner setup requires a ready workload service. The old shared `-vm` and `-build`
namespaces remain as configuration and migration resources. Active workloads use
the namespaces assigned to their job.

### Use the private container registry

Reference images in Kubernetes deployments through the k3s registry mirror,
using the digest returned by the publisher:
`container-registry.local:5000/<repository>@sha256:<digest>`.

Kernel build Jobs push manifests to the in-cluster registry service at
`http://registry-service.docker-registry.svc.cluster.local`. Kubelet and
KubeVirt pull the resulting image through the k3s mirror shown above.
Kernel images are shared CI artifacts. The service permits kernel publication,
while infrastructure images use the operator publishing helper. Ansible deploys
the kernel builder, workload service, kpd and GitLab runner images by digest.

The gateway accepts pushes only for `private_registry_push_repositories`, which
defaults to `linux-kernel-containerdisk`. Anyone who can reach the registry
service can push to listed repositories, so list only images that consumers pin
by digest. Nightly cleanup prunes only `linux-kernel-containerdisk`. Images in
other listed repositories remain until an operator deletes them.

### The test VM container disk

Manage the `kubevirt-runner` and `blktests` package bundles in
[linux-nvme/ci-containers](https://github.com/linux-nvme/ci-containers).

### Selecting host devices for a VM

The `host_devices` input accepts a comma-separated list or `||`-separated
alternatives:

```yaml
- uses: <owner>/<repository>/.github/actions/kubevirt-action@<ref>
  with:
    host_devices: nvme-wdc-zn540,nvme-wdc-sn640 || hba-broadcom-sas34xx
```

The runner set reports its device types in `CI_HOST_DEVICE_TYPES`. The action
selects the first alternative whose device types are all offered. If no
alternative can be served, the step fails immediately.
GitLab jobs pass the same syntax in `KUBEVIRT_HOST_DEVICES` and get
`CI_HOST_DEVICE_TYPES` from their runner.

### FreeBSD test VMs

FreeBSD guests are supported for running tests (primarily `nvme-cli`) against
the passed-through NVMe devices. Select them with the `distro` input (GitHub) or
`KUBEVIRT_DISTRO` (GitLab), or implicitly by pointing `container_disk_image` /
`KUBEVIRT_CONTAINER_DISK_IMAGE` at an image whose reference contains `freebsd`:

```yaml
nvme-cli-freebsd:
  extends: .kubevirt
  tags: [kubevirt, nvme-wdc-sn640]
  variables:
    KUBEVIRT_DISTRO: "freebsd"
    KUBEVIRT_HOST_DEVICES: "nvme-wdc-sn640"
    KUBEVIRT_RUN_CMDS: |
      nvmecontrol devlist
      sudo nvme id-ctrl /dev/nvme0
```

The equivalent for the composite action:

```yaml
- uses: linux-blktests/blktests-ci/.github/actions/kubevirt-action@main
  with:
    distro: freebsd
    host_devices: nvme-wdc-sn640
    run_cmds: |
      nvmecontrol devlist
      sudo nvme id-ctrl /dev/nvme0
```

**Custom kernels are not supported for FreeBSD.** The kernel-builder path builds
Linux, and KubeVirt's `kernelBoot` injects that kernel into the domain. Passing
`kernel_version` / `KUBEVIRT_KERNEL_VERSION` for a FreeBSD guest fails the job
instead of quietly booting the image's own kernel, so results are never reported
for a kernel nobody asked for. FreeBSD VMs always boot the kernel that ships in
the container disk.

Guest provisioning differs from the Linux path in three ways that are worth
knowing when debugging a job:

- **No virtio-fs.** FreeBSD has no virtio-fs driver (`sys/dev/virtio` provides
  p9fs, not fs), so the init script cannot be delivered through a ConfigMap
  mount the way `vm-init.sh.j2` is. `vm-init-freebsd.sh.j2` is rendered
  host-side and embedded base64-encoded in the NoCloud user-data, where
  [`nuageinit(7)`](https://man.freebsd.org/cgi/man.cgi?query=nuageinit&sektion=7)'s
  `write_files` unpacks it and `runcmd` starts it.
  The VM still gets one virtiofs share, `memfd-anchor`, which the guest never
  mounts. KubeVirt backs guest RAM with a shared memfd only when a VMI has a
  virtiofs share, as the Linux VMs do. Without one the RAM is anonymous memory
  that QEMU marks for transparent huge pages, and pinning it for the
  passed-through NVMe devices compacts host memory synchronously. On fragmented
  nodes this delayed the domain start past virt-handler's 20 s `SyncVMI`
  deadline, which left the VMI without an IP or failed the job's wait for
  `Running`.
- **nuageinit, not cloud-init.** The `BASIC-CLOUDINIT` images run FreeBSD's own
  nuageinit, which implements a subset of cloud-config with slightly different
  keys (`sudo` is a string, not a list). This is why `entrypoint.sh` writes
  separate user-data for FreeBSD guests. Note that nuageinit implements both
  `locked` and `lock_passwd` as `pw lock`, which locks the whole account and
  makes sshd reject the key with *"account is locked"*, so neither is set; the
  user is created without a usable password anyway.
- **Namespaces recreated with nvme-cli.** Like `prepare-nvme-devices.sh` on
  Linux, the guest deletes all namespaces and creates one full-capacity
  namespace with 512-byte blocks, zoned on ZNS drives. It uses nvme-cli because
  `nvmecontrol ns delete` attaches a 2-byte dummy buffer to the command, and
  mapping that buffer for DMA panics the FreeBSD 15.1 kernel. The kernel also
  keeps a deleted namespace flagged as gone after it is recreated, so the guest
  then re-attaches the `nvme` driver (`devctl disable` and `devctl enable`) to
  enumerate the controller as at boot. A drive whose namespace cannot be
  recreated, or whose disk does not come back, fails provisioning.
  The discovered devices are written to `/etc/ci-devices.env` in the
  guest as `NVME_CTRL<N>` (controller nodes), `NVME_NS<N>` (namespace character
  devices) and `BDEV<N>` (the `nvd(4)`/`nda(4)` disks), and the action sources
  that file before running your commands, so they are plain environment
  variables. There is no `ZBD<N>`. On clusters behind mitmproxy the file also
  carries the proxy variables, and `sudo` keeps them, because FreeBSD has no
  `/etc/environment`.

> **Do not request ZNS drives for FreeBSD jobs yet.** The guest creates a zoned
> namespace on them as `prepare-nvme-devices.sh` does, but FreeBSD 15.1 cannot
> use ZNS namespaces, so provisioning fails. Use conventional parts such as
> `nvme-wdc-sn640`.

The guest gets `bash`, `sudo`, `jq` and `nvme-cli` from `pkg`. Note that
`nvme-cli` is the Linux utility and several of its subcommands rely on
`/sys/class/nvme`, which does not exist on FreeBSD
([FreeBSD bug 288161](https://bugs.freebsd.org/bugzilla/show_bug.cgi?id=288161));
`nvmecontrol(8)` from the base system is the native equivalent.

#### The FreeBSD container disk

The VM template defaults to
[`ghcr.io/linux-nvme/blktests-freebsd-containerdisk`](https://github.com/linux-nvme/ci-containers/pkgs/container/blktests-freebsd-containerdisk),
which [linux-nvme/ci-containers](https://github.com/linux-nvme/ci-containers)
builds from the official FreeBSD `BASIC-CLOUDINIT` UFS VM image. The FreeBSD
release and the image checksum are pinned in `ci-containers.yaml` there.

### Download a VM image

You might need to issue this command several times until the vmexport timeout
stops canceling it. The image should be in raw format to be consumed by qemu, or
in a compressed format to reuse it with KubeVirt (see the virtctl manual).

```
#via shutoff vm
virtctl vmexport download vmexportname --vm <vm-name> --format raw --output=/path/to/vm-export.raw --port-forward
#or via snapshot:
virtctl vmexport download vmexportname --snapshot <vm-snapshot-name> --format raw --output=/path/to/vm-export.raw --port-forward
```

### Add PCIe passthrough devices

To add another device, edit and commit
`playbooks/roles/k8s-install-kubevirt/tasks/kubevirt-config.yaml` with a new
`pciHostDevices` entry. Use `lspci -n` to get the vendor and device ID of the
PCIe device that KubeVirt VMs should consume. See
[Declare PCIe passthrough devices](#declare-pcie-passthrough-devices) for how the
list is used.

You do not rebind the driver by hand. The `configure-physical-k8s-cluster-node`
play derives the `vfio-pci.ids=` kernel argument from the `pciHostDevices` list,
so once the new ID is in the manifest, re-run the host configuration to bind it to
`vfio-pci` on boot:
```
ansible-playbook -i k8s-inventory.yaml playbooks/install-k8s-requirements.yaml --ask-vault-pass --ask-become-pass
```
The new ID is merged into each node's kernel command line (existing IDs are
preserved); reboot the node for the kernel to actually bind the device to
`vfio-pci`. The play prints a reminder whenever a reboot is pending. The merge is
additive, so removing a device from `pciHostDevices` does not unbind it on the
host. To reclaim it, delete the ID from the node's kernel command line by hand
(the `/etc/default/grub.d/99-vfio-passthrough.cfg` drop-in on Debian, or
`grubby --remove-args` on RedHat) and reboot.

The same playbook run also re-applies the manifest to the running cluster so
KubeVirt permits the device. To update only the cluster side without touching the
host binding, apply it directly from one of the control nodes:
```
kubectl apply -f kubevirt-config.yaml
```

The new PCIe device can then be consumed in new KubeVirt deployments.

#### SMR HDDs behind SAS HBAs

Unlike the NVMe drives (e.g. the WDC ZN540), which are themselves PCIe endpoints
rebound to `vfio-pci` individually, an SMR / host-managed (ZBC) HDD is a SAS/SATA
disk sitting behind a SAS HBA. The PCIe endpoint is the HBA, not the disk, so
passthrough happens at HBA granularity: the whole controller, and every disk
attached to it, is handed to the VM.

To pass through an individual SMR disk, connect each SMR disk to its own HBA so
that per-HBA passthrough is equivalent to per-disk passthrough. When binding the
HBAs to `vfio-pci`, make sure that:
- each HBA you pass through sits in its own IOMMU group
  (`ls /sys/kernel/iommu_groups/`), and
- the OS / Longhorn storage disks are not attached to any HBA you bind (binding
  takes the disks away from the host).

The Broadcom/LSI SAS 9400-series Tri-Mode HBAs are already declared in
`kubevirt-config.yaml`, pooled under one resource name
(`devices.kubevirt.io/hba-broadcom-sas34xx`) because several models share a PCI
device ID and KubeVirt cannot tell them apart anyway. Confirm the IDs present on
your hosts with:
```
lspci -nn -d 1000:
```
Add any missing IDs to `pciHostDevices`; the host configuration play then binds
them to `vfio-pci` automatically by deriving `vfio-pci.ids=1000:00ac,...` from the
manifest (see above). A node reboot applies it.

Request the HBA like any other host device; the runner tag and `host_devices` /
`KUBEVIRT_HOST_DEVICES` plumbing is device-agnostic. Because the resource is a
pool, requesting it N times yields N (arbitrary) HBAs:
```yaml
blktests-smr:
  extends: .kubevirt
  tags: [kubevirt, hba-broadcom-sas34xx]
  variables:
    KUBEVIRT_HOST_DEVICES: "hba-broadcom-sas34xx"
    KUBEVIRT_RUN_CMDS: |
      cd blktests && ./check zbd
```
Inside the VM, the (generalized) `prepare-nvme-devices.sh` discovers any
host-managed/host-aware disk from `/sys/block/*/queue/zoned` and exports it as
`ZBD<N>` in `/etc/environment`, exactly like an NVMe ZNS namespace. The guest
kernel must provide `CONFIG_SCSI_MPT3SAS` and `CONFIG_BLK_DEV_ZONED`.

### Access the Rook Ceph dashboard

On the workstation, in a separate shell:
```
kubectl port-forward "service/rook-ceph-mgr-dashboard" 8443 -n rook-ceph
```
Then open https://localhost:8443/.

For login credentials, see the
[Rook docs](https://rook.io/docs/rook/v1.13/Storage-Configuration/Monitoring/ceph-dashboard/#login-credentials).

For the Prometheus dashboard, query the IP with:
```
echo "http://$(kubectl -n rook-ceph -o jsonpath={.status.hostIP} get pod prometheus-rook-prometheus-0):30900"
```

### Access the Longhorn dashboard

On the workstation, in a separate shell:
```
kubectl port-forward -n longhorn-system svc/longhorn-frontend 8080:80
```
Then open http://localhost:8080.

### Upload a new KubeVirt cloud image

In a separate terminal on the workstation where the image to upload is located,
open the upload proxy port:
```
kubectl port-forward -n cdi service/cdi-uploadproxy 18443:443
```
In a second terminal, upload the image:
```
virtctl image-upload dv <image-name> --size=5Gi --image-path <image-path> --uploadproxy-url=https://127.0.0.1:18443 --storage-class longhorn --insecure --force-bind --volume-mode block --namespace <namespace>
```

If the upload fails because the size option is too small, delete the PVCs and the
related cdi-upload pod:
```
kubectl delete datavolume <image-name>
```

### Query the KubeVirt version
```
kubectl get kubevirt.kubevirt.io/kubevirt -n kubevirt -o=jsonpath="{.status.observedKubeVirtVersion}"
```

### Update KubeVirt

Read the documentation first to be sure nothing changed.
```
export RELEASE=v1.4.0
kubectl apply -f https://github.com/kubevirt/kubevirt/releases/download/${RELEASE}/kubevirt-operator.yaml
```

### Run virsh in a virt-launcher pod

See the
[KubeVirt virsh guide](https://kubevirt.io/user-guide/debug_virt_stack/virsh-commands/).

### Run an Ansible playbook inside a KubeVirt VM

See the
[KubeVirt access guide](https://kubevirt.io/user-guide/virtual_machines/accessing_virtual_machines/).

Add `$HOME/.ssh/virtctl-proxy-config`:
```
Host vmi/*
   ProxyCommand virtctl port-forward --stdio=true %h %p
Host vm/*
   ProxyCommand virtctl port-forward --stdio=true %h %p
```
And `virtual-inventory.yaml`:
```
virtual_k8s_cluster_nodes:
  hosts:
    masternode:
      ansible_host: vmi/k8s-masternode
```
Then run, on a machine that can reach the VMs via `virtctl ssh`:
```
ansible-playbook -i virtual-inventory.yaml playbooks/<your-playbook>.yaml --ask-vault-pass --ask-become-pass --ssh-common-args "-F $HOME/.ssh/virtctl-proxy-config"
```

Hint: install the qemu-guest-agent package via your playbook if the inventory
contains VMs.

With this `virtctl-proxy-config` you can also use the system ssh to connect to
KubeVirt VMs instead of virtctl:
```
ssh user@vmi/vmname.namespace -i $HOME/.ssh/identity -F $HOME/.ssh/virtctl-proxy-config
```

### Drive a test VM step by step

Callers outside GitHub Actions and GitLab CI can invoke the KubeVirt entrypoint
one step at a time from a pod that holds a workload session (`/ci/credentials`).
Set `CI_VM_NAME` and run every step from the same working directory used to
create the VM. The directory keeps the VM's SSH key and manifests between calls.

Set any needed `INPUT_*` variables as you would for the action, then run:

```sh
ENTRYPOINT=/path/to/kubevirt-action/entrypoint.sh
export CI_VM_NAME=vm-agent-1
"$ENTRYPOINT" install_requirements
"$ENTRYPOINT" create_vm
"$ENTRYPOINT" exec_vm 'uname -r'
"$ENTRYPOINT" copy_to_vm ./local /tmp/target
"$ENTRYPOINT" copy_from_vm results out
"$ENTRYPOINT" save_vm_console ./console.log
"$ENTRYPOINT" cleanup_vm
```

To build and boot a CI kernel from a public tree and ref, use a new
`GITHUB_OUTPUT` file for each build:

```sh
ENTRYPOINT=/path/to/kubevirt-action/entrypoint.sh
BUILD_ENTRYPOINT=/path/to/kernel-build-action/entrypoint.sh
GITHUB_OUTPUT="$PWD/build-1.out"
INPUT_KERNEL_TREE=https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git
INPUT_KERNEL_REF=refs/heads/master
export GITHUB_OUTPUT INPUT_KERNEL_TREE INPUT_KERNEL_REF
: > "$GITHUB_OUTPUT"
"$ENTRYPOINT" install_build_requirements
"$BUILD_ENTRYPOINT" build
. "$GITHUB_OUTPUT"
# If a VM holds an assigned drive, free it before creating the new VM.
"$ENTRYPOINT" cleanup_vm
INPUT_KERNEL_VERSION=$kernel_version INPUT_KERNEL_IMAGE_DIGEST=$kernel_image_digest "$ENTRYPOINT" create_vm
INPUT_JOB_NAME=$job_name "$BUILD_ENTRYPOINT" cleanup
```

The build Job must reach the selected tree over the network. Only one build
can run at a time per session. Its deadline is controlled by
`KERNEL_BUILD_TIMEOUT_SECONDS`, which the admission policy caps.

Relative VM paths for `copy_to_vm` and `copy_from_vm` start in the VM user's
home directory. `run_ssh_cmds` remains available for CI and is equivalent to
`create_vm` followed by `exec_vm "$INPUT_RUN_CMDS"`.

## Roadmap

Known limitations and planned improvements:

- Make the VM resources configurable (e.g. through instance types).
- Measure and tune kernel-build CPU, memory and ephemeral-storage defaults for
  each cluster through the `kernel_build_*` variables.
- Make `pciHostDevices` configurable in `variables.yaml` instead of hard-coding
  it in `playbooks/roles/k8s-install-kubevirt/tasks/kubevirt-config.yaml`.
- Add an Ansible playbook for deploying k3s on the cluster nodes.
- Add an Ansible playbook for registering the self-hosted registry on the
  workstation in a non-destructive way.
- Add an Ansible playbook for deleting a runner scale set.
- Pin the kpd Deployment to the image digest that the role just pushed instead
  of the mutable `kernel-patches-daemon:latest` tag. A rebuilt image currently
  only reaches a running instance when its pod happens to restart, because the
  pod spec is unchanged. Config and wrapper changes already roll the pod through
  a checksum annotation.
