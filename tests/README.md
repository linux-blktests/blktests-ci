# CI regression checks

Run these from the repository root. The checks use local fixtures and do not
contact a Kubernetes cluster or read deployment credentials.

Requirements: Python 3.11 or newer, Jinja2, PyYAML, Bash, OpenSSL, curl, and
Docker for the registry integration checks. The admission module uses the Go
toolchain declared in `admission/go.mod`.

```sh
CI_CONTAINER_TESTS=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -q
go -C tests/admission test -count=1 ./...
git diff --check
```

Without `CI_CONTAINER_TESTS=1`, the four Docker integration checks are skipped.
They use temporary local registries, remove their containers, and do not push
to a deployment registry.

The suite covers artifact handling, publication, proxy behavior, workload
credentials and cleanup, TLS requests, provider template rendering, GitLab TOML,
and redeploy selection. Admission checks render the actual policy templates
and evaluate them with CEL and Kubernetes' quantity library.
Use `-count=1` because templates loaded by the Python renderer are outside Go's
test-cache dependency tracking.

Ansible loading can be checked without executing playbooks:

```sh
ansible-playbook --syntax-check -i localhost, playbooks/update-ci-isolation.yaml
ansible-playbook --syntax-check -i localhost, playbooks/setup-github-runner-scale-set.yaml
ansible-playbook --syntax-check -i localhost, playbooks/setup-gitlab-runner-scale-set.yaml
ansible-playbook --syntax-check -i localhost, playbooks/install-k8s-requirements.yaml
```

These checks do not establish cluster compatibility. A deployment trial must
also verify the generated resources, both runner providers, workload teardown,
kernel builds, VM startup, artifact collection and console logs.
