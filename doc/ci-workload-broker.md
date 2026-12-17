# CI workload service

The workload service, `ci-workload-broker` in namespace `ci-system`, gives every
runner pod its own short-lived Kubernetes identity and two namespaces, one for
kernel builds and one for VMs. It removes them when the pod ends. GitHub and
GitLab runner pods use the same service. In the sketch, `U` is the runner pod's
uid.

The broker also accepts the `kubevirt-actions-runner` service account in
namespaces labeled `ci.blktests.io/workload-client: "true"`, in addition to
the `gh-runner-*` and `gl-runner-*` namespaces. Only cluster administrators in
the `system:masters` group can add or change this label. The
`ci-workload-client-label` admission policy enforces that boundary. A client
namespace must be accepting workloads and have a registered
`ci-workload-settings` ConfigMap.

```text
                           Kubernetes API (k3s)
               (2) TokenReview   (3) create objects   (4) TokenRequest
                       ^                 ^                   ^
                       +-----------------+-------------------+
                                         |
  ci-system                              |                            logging
  +--------------------------------------+------------+    (6)    +--------------+
  | ci-workload-broker   Deployment, HTTPS :8443       |--------->| Loki         |
  |   POST /v1/credentials    POST /v1/logs            |          | console logs |
  |   GET  /healthz /readyz   cleanup loop every 30 s  |          +--------------+
  +--------------------------------------^------------+
                                         |  (1) pod-bound token, TLS pinned to the broker CA
                                         |  (4) kubeconfig with a 10-minute ci-job-U token
  gh-runner-<set>  (or gl-runner-<set>)  |
  +--------------------------------------+------------+
  | runner pod, uid U                                  |
  |   init container workload-credentials              |
  |     client.py init  ->  /ci/credentials/config     |
  |   runner container: kubectl, token from the        |
  |     exec helper client.py token (renews it)        |
  | ConfigMaps: ci-workload-settings, ci-workload-broker-ca
  +-------------------------+--------------------------+
                            |  (5) kubectl as ci-job-U, rights only in its two namespaces
             +--------------+-------------------+
             v                                  v
  ci-build-U                           ci-vm-U
  +----------------------------+       +------------------------------+
  | kernel build Job           |       | VMs, VMIs, virt-launcher pods|
  | scripts, mitmproxy CA      |       | cloud-init, shared VM CMs    |
  | quota, limits, net policy  |       | quota, net policy            |
  +----------------------------+       +------------------------------+

  ci-identities-<hash>:  ServiceAccount ci-job-U  +  Secret ci-job-U (token binding)
```

1. The init container sends the pod's own service account token. The
   connection trusts only the broker's CA and uses no proxy.
2. The service checks the token with a TokenReview. It accepts only a
   `kubevirt-actions-runner` token bound to a live pod. The runner set must
   accept work, and the session must be within its lifetime.
3. It creates the job's objects from `ci-workload-settings`: `ci-vm-U` and
   `ci-build-U`, the identity `ci-job-U` and its role bindings, quotas, limits,
   network policies and copies of the shared ConfigMaps.
4. It returns a 10-minute token for `ci-job-U`. `client.py token` renews it
   while the pod runs.
5. Workflow steps run kubectl as `ci-job-U`, which has rights only in `ci-vm-U`
   and `ci-build-U`.
6. `/v1/logs` reads console logs from Loki, only for VM pods that carry the
   caller's owner label.
7. Every 30 seconds the cleanup loop deletes both namespaces and the identity
   once the pod has ended, the runner set is paused, or the session's lifetime
   has run out.

Around the service, admission policies enforce owner labels and protect the
shared ConfigMaps, network policies limit what each namespace can reach, and the
runner account itself has no rights to create anything. Limits and lifetimes are
described under [Workload namespaces](../README.md#workload-namespaces).

The code is in `ci/workload-broker/`, and its deployment templates are in
`playbooks/roles/k8s-install-ci-workload-broker/`.
