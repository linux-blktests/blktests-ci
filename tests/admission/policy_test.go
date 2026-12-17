// SPDX-License-Identifier: GPL-2.0-or-later
//
// Copyright (c) 2026 Western Digital Corporation or its affiliates.

package admission

import (
	"encoding/json"
	"os/exec"
	"path/filepath"
	"testing"

	"github.com/google/cel-go/cel"
	kubejson "k8s.io/apimachinery/pkg/util/json"
	"k8s.io/apiserver/pkg/cel/library"
)

const runnerUID = "11111111-1111-1111-1111-111111111111"
const otherUID = "22222222-2222-2222-2222-222222222222"
const ownerLabel = "ci.blktests.io/runner-uid"

type expression struct {
	Name       string `json:"name"`
	Expression string `json:"expression"`
}

type policy struct {
	Spec struct {
		MatchConditions []expression `json:"matchConditions"`
		Variables       []expression `json:"variables"`
		Validations     []expression `json:"validations"`
	} `json:"spec"`
}

func render(t *testing.T, relative string, names ...string) []byte {
	t.Helper()
	script := `
import json, sys, yaml
from pathlib import Path
from jinja2 import Environment, StrictUndefined
root = Path("../..")
context = dict(
    runner_namespace="gh-runner-test",
    runner_identity_namespace="ci-identities-0123456789abcdef0123456789abcdef",
    runner_uid="11111111-1111-1111-1111-111111111111",
    ci_vm_cpu_max=8, ci_vm_memory_max="16Gi", ci_vm_max_instances=4,
    vm_name="test-vm", host_devices=[], vm_user="runner",
    vm_ssh_authorized_keys="ssh-ed25519 fixture", architecture="amd64",
    kernel_version="", container_disk_image="", distro="fedora",
    job_name="test-build", namespace="gh-runner-test-build",
    builder_image="registry.invalid/builder@sha256:" + "a"*64,
    kernel_tree="https://example.invalid/linux", kernel_ref="main",
    kernel_tag_overwrite="", active_deadline_seconds=10800,
)
template = Environment(undefined=StrictUndefined).from_string((root / sys.argv[1]).read_text())
items = [item for item in yaml.safe_load_all(template.render(**context)) if item]
if len(sys.argv) > 2:
    items = [item for item in items if item["kind"] == "ValidatingAdmissionPolicy" and item["metadata"]["name"] == sys.argv[2]]
print(json.dumps(items[0]))
`
	args := append([]string{"-c", script, relative}, names...)
	result, err := exec.Command("python3", args...).CombinedOutput()
	if err != nil {
		t.Fatalf("render %s: %v\n%s", relative, err, result)
	}
	return result
}

func object(t *testing.T, relative string) map[string]any {
	t.Helper()
	var value map[string]any
	if err := kubejson.Unmarshal(render(t, relative), &value); err != nil {
		t.Fatal(err)
	}
	return value
}

func clone(value map[string]any) map[string]any {
	encoded, _ := json.Marshal(value)
	var result map[string]any
	_ = kubejson.Unmarshal(encoded, &result)
	return result
}

func nested(value map[string]any, keys ...string) map[string]any {
	for _, key := range keys {
		value = value[key].(map[string]any)
	}
	return value
}

func compilePolicy(t *testing.T, rules policy) map[string]cel.Program {
	t.Helper()
	env, err := cel.NewEnv(
		cel.Variable("request", cel.DynType),
		cel.Variable("object", cel.DynType),
		cel.Variable("oldObject", cel.DynType),
		cel.Variable("variables", cel.MapType(cel.StringType, cel.DynType)),
		library.Quantity(),
	)
	if err != nil {
		t.Fatal(err)
	}
	programs := map[string]cel.Program{}
	all := append(append(append([]expression{}, rules.Spec.MatchConditions...), rules.Spec.Variables...), rules.Spec.Validations...)
	for _, item := range all {
		ast, issues := env.Compile(item.Expression)
		if issues.Err() != nil {
			t.Fatalf("compile expression %q: %v", item.Name, issues.Err())
		}
		program, err := env.Program(ast)
		if err != nil {
			t.Fatal(err)
		}
		programs[item.Expression] = program
	}
	return programs
}

func checkPolicy(t *testing.T, rules policy, programs map[string]cel.Program, request map[string]any, current, old any, want bool) {
	t.Helper()
	variables := map[string]any{}
	data := map[string]any{
		"object": current, "oldObject": old, "variables": variables, "request": request,
	}
	for _, condition := range rules.Spec.MatchConditions {
		value, _, err := programs[condition.Expression].Eval(data)
		if err != nil || value.Value() != true {
			t.Fatalf("policy did not match fixture: %v", err)
		}
	}
	for _, variable := range rules.Spec.Variables {
		value, _, err := programs[variable.Expression].Eval(data)
		if err != nil {
			t.Fatal(err)
		}
		variables[variable.Name] = value
	}
	allowed := true
	for _, validation := range rules.Spec.Validations {
		value, _, err := programs[validation.Expression].Eval(data)
		if err != nil || value.Value() != true {
			allowed = false
			if want {
				t.Errorf("unexpected rejection: %s: %v", validation.Expression, err)
			}
		}
	}
	if allowed != want {
		t.Errorf("admitted=%v, want %v", allowed, want)
	}
}

func TestWorkloadAdmission(t *testing.T) {
	templates := "playbooks/roles/k8s-install-kubevirt-actions-runner-controller/templates"
	var rules policy
	if err := json.Unmarshal(render(t, filepath.Join(templates, "ci-workload-policy.yaml.j2")), &rules); err != nil {
		t.Fatal(err)
	}
	programs := compilePolicy(t, rules)
	vm := object(t, filepath.Join(templates, "vm.yaml.j2"))
	vmi := map[string]any{
		"kind":     "VirtualMachineInstance",
		"metadata": clone(nested(vm, "spec", "template", "metadata")),
		"spec":     clone(nested(vm, "spec", "template", "spec")),
	}
	job := object(t, "playbooks/roles/kernel-builder-k8s-job/templates/kernel-build-job.yaml.j2")
	config := map[string]any{
		"kind":     "ConfigMap",
		"metadata": map[string]any{"labels": map[string]any{ownerLabel: runnerUID}},
	}
	cases := []struct {
		name      string
		base      map[string]any
		operation string
		uid       string
		mutate    func(map[string]any)
		old       map[string]any
		allowed   bool
	}{
		{"normal VM template", vm, "CREATE", runnerUID, nil, nil, true},
		{"normal VMI", vmi, "CREATE", runnerUID, nil, nil, true},
		{"normal build template", job, "CREATE", runnerUID, nil, nil, true},
		{"normal config", config, "CREATE", runnerUID, nil, nil, true},
		{"own deletion", config, "DELETE", runnerUID, nil, config, true},
		{"foreign deletion", config, "DELETE", otherUID, nil, config, false},
		{"foreign creation", config, "CREATE", otherUID, nil, nil, false},
		{"missing pod identity", config, "CREATE", "", nil, nil, false},
		{"ownership transfer", config, "UPDATE", otherUID, func(o map[string]any) {
			nested(o, "metadata", "labels")[ownerLabel] = otherUID
		}, config, false},
		{"different template owner", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "metadata", "labels")[ownerLabel] = otherUID
		}, nil, false},
		{"memory boundary", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "resources", "requests")["memory"] = "16Gi"
			nested(o, "spec", "template", "spec", "domain", "resources")["limits"] = map[string]any{"memory": "16Gi", "cpu": "4"}
		}, nil, true},
		{"excess memory", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "resources", "requests")["memory"] = "17Gi"
		}, nil, false},
		{"excess guest memory", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain")["memory"] = map[string]any{"guest": "32Gi"}
		}, nil, false},
		{"excess CPU topology", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "cpu")["sockets"] = 3
		}, nil, false},
		{"excess CPU hotplug", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "cpu")["maxSockets"] = 3
		}, nil, false},
		{"additional VM hook", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "metadata")["annotations"] = map[string]any{
				"hooks.kubevirt.io/hookSidecars": `[{"image":"example.invalid/extra"}]`,
			}
		}, nil, false},
		{"additional VM volume", vm, "CREATE", runnerUID, func(o map[string]any) {
			spec := nested(o, "spec", "template", "spec")
			spec["volumes"] = append(spec["volumes"].([]any), map[string]any{"name": "extra", "secret": map[string]any{"secretName": "fixture"}})
		}, nil, false},
		{"build token override", job, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["automountServiceAccountToken"] = true
		}, nil, false},
		{"controller finalizer", vmi, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "metadata")["finalizers"] = []any{"kubevirt.io/foregroundDeleteVirtualMachine"}
		}, nil, true},
		{"unsupported finalizer", config, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "metadata")["finalizers"] = []any{"example.invalid/hold"}
		}, nil, false},
		{"pod template finalizer", job, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "metadata")["finalizers"] = []any{"example.invalid/hold"}
		}, nil, false},
		{"secondary VM network", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["networks"] = []any{
				map[string]any{"name": "outside", "multus": map[string]any{"networkName": "outside"}},
			}
		}, nil, false},
		{"VM network defaults", vm, "CREATE", runnerUID, func(o map[string]any) {
			delete(nested(o, "spec", "template", "spec", "domain", "devices"), "interfaces")
			delete(nested(o, "spec", "template", "spec"), "networks")
		}, nil, false},
		{"VM profile reference", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec")["instancetype"] = map[string]any{"name": "fixture"}
		}, nil, false},
		{"VM missing resource limits", vm, "CREATE", runnerUID, func(o map[string]any) {
			delete(nested(o, "spec", "template", "spec", "domain", "resources"), "limits")
		}, nil, false},
		{"VM CPU pinning", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "cpu")["dedicatedCpuPlacement"] = true
		}, nil, false},
		{"VM priority override", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["priorityClassName"] = "system-cluster-critical"
		}, nil, false},
		{"VM resource device alias", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "devices")["hostDevices"] = []any{
				map[string]any{"name": "fixture", "deviceName": "cpu"},
			}
		}, nil, false},
		{"build priority override", job, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["priorityClassName"] = "system-cluster-critical"
		}, nil, false},
		{"nested volume template", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec")["dataVolumeTemplates"] = []any{map[string]any{"metadata": map[string]any{"name": "fixture"}}}
		}, nil, false},
		{"bridge interface", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec", "domain", "devices")["interfaces"] = []any{
				map[string]any{"name": "default", "bridge": map[string]any{}},
			}
		}, nil, false},
		{"cloud init secret", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["volumes"] = []any{
				map[string]any{"name": "seed", "cloudInitNoCloud": map[string]any{
					"secretRef": map[string]any{"name": "fixture"},
				}},
			}
		}, nil, false},
		{"VM service account volume", vm, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["volumes"] = []any{
				map[string]any{"name": "credential", "serviceAccount": map[string]any{"serviceAccountName": "default"}},
			}
		}, nil, false},
		{"build without deadline", job, "CREATE", runnerUID, func(o map[string]any) {
			delete(nested(o, "spec"), "activeDeadlineSeconds")
		}, nil, false},
		{"excess build deadline", job, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec")["activeDeadlineSeconds"] = 10801
		}, nil, false},
		{"build projected credential", job, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["volumes"] = []any{
				map[string]any{"name": "credential", "projected": map[string]any{"sources": []any{
					map[string]any{"serviceAccountToken": map[string]any{"path": "token"}},
				}}},
			}
		}, nil, false},
		{"build secret environment", job, "CREATE", runnerUID, func(o map[string]any) {
			containers := nested(o, "spec", "template", "spec")["containers"].([]any)
			containers[0].(map[string]any)["envFrom"] = []any{
				map[string]any{"secretRef": map[string]any{"name": "fixture"}},
			}
		}, nil, false},
		{"build pod resource override", job, "CREATE", runnerUID, func(o map[string]any) {
			nested(o, "spec", "template", "spec")["resources"] = map[string]any{
				"limits": map[string]any{"cpu": "100"},
			}
		}, nil, false},
	}
	for _, actor := range []string{"legacy", "scoped"} {
		for _, test := range cases {
			t.Run(actor+"/"+test.name, func(t *testing.T) {
				value := clone(test.base)
				if test.mutate != nil {
					test.mutate(value)
				}
				var old any
				if test.old != nil {
					old = clone(test.old)
				}
				var current any = value
				if test.operation == "DELETE" {
					current = nil
				}
				namespace := "gh-runner-test-vm"
				if value["kind"] == "Job" {
					namespace = "gh-runner-test-build"
				}
				info := map[string]any{
					"username": "system:serviceaccount:gh-runner-test:kubevirt-actions-runner",
					"extra":    map[string]any{"authentication.kubernetes.io/pod-uid": []string{test.uid}},
				}
				if actor == "scoped" {
					namespace = "ci-vm-" + runnerUID
					if value["kind"] == "Job" {
						namespace = "ci-build-" + runnerUID
					}
					info["username"] = "system:serviceaccount:ci-identities-0123456789abcdef0123456789abcdef:ci-job-" + test.uid
					info["extra"] = map[string]any{}
				}
				nested(value, "metadata")["namespace"] = namespace
				if old != nil {
					nested(old.(map[string]any), "metadata")["namespace"] = namespace
				}
				checkPolicy(t, rules, programs, map[string]any{
					"operation": test.operation, "namespace": namespace, "userInfo": info,
				}, current, old, test.allowed)
			})
		}
	}
}

func TestBrokerAdmission(t *testing.T) {
	path := "playbooks/roles/k8s-install-ci-workload-broker/templates/broker-policy.yaml.j2"
	var rules policy
	if err := json.Unmarshal(render(t, path), &rules); err != nil {
		t.Fatal(err)
	}
	programs := compilePolicy(t, rules)
	namespace := map[string]any{
		"kind": "Namespace", "metadata": map[string]any{
			"name": "ci-build-" + runnerUID,
			"labels": map[string]any{
				ownerLabel: runnerUID, "ci.blktests.io/managed": "true",
				"pod-security.kubernetes.io/enforce":         "restricted",
				"pod-security.kubernetes.io/enforce-version": "latest",
			},
		},
	}
	binding := map[string]any{
		"kind": "RoleBinding", "metadata": map[string]any{
			"name": "ci-workload", "labels": map[string]any{
				ownerLabel: runnerUID, "ci.blktests.io/managed": "true",
			},
		},
		"roleRef": map[string]any{"kind": "ClusterRole", "name": "ci-build-workload"},
		"subjects": []any{map[string]any{
			"kind": "ServiceAccount", "name": "ci-job-" + runnerUID,
			"namespace": "ci-identities-0123456789abcdef0123456789abcdef",
		}},
	}
	cases := []struct {
		name    string
		base    map[string]any
		mutate  func(map[string]any)
		allowed bool
	}{
		{"workload namespace", namespace, nil, true},
		{"unrelated namespace", namespace, func(o map[string]any) {
			nested(o, "metadata")["name"] = "kube-system"
		}, false},
		{"unmanaged namespace", namespace, func(o map[string]any) {
			delete(nested(o, "metadata", "labels"), "ci.blktests.io/managed")
		}, false},
		{"unrestricted build namespace", namespace, func(o map[string]any) {
			nested(o, "metadata", "labels")["pod-security.kubernetes.io/enforce"] = "privileged"
		}, false},
		{"workload binding", binding, nil, true},
		{"excess binding", binding, func(o map[string]any) {
			nested(o, "roleRef")["name"] = "cluster-admin"
		}, false},
		{"foreign subject", binding, func(o map[string]any) {
			o["subjects"].([]any)[0].(map[string]any)["name"] = "ci-job-" + otherUID
		}, false},
		{"foreign account namespace", binding, func(o map[string]any) {
			o["subjects"].([]any)[0].(map[string]any)["namespace"] = "kube-system"
		}, false},
		{"scoped service reader", binding, func(o map[string]any) {
			nested(o, "roleRef")["name"] = "ci-workload-broker-reader"
			o["subjects"] = []any{map[string]any{
				"kind": "ServiceAccount", "name": "workload-broker", "namespace": "ci-system",
			}}
		}, true},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			value := clone(test.base)
			if test.mutate != nil {
				test.mutate(value)
			}
			target := ""
			if value["kind"] != "Namespace" {
				target = "ci-build-" + runnerUID
			}
			checkPolicy(t, rules, programs, map[string]any{
				"operation": "CREATE", "namespace": target,
				"userInfo": map[string]any{"username": "system:serviceaccount:ci-system:workload-broker"},
			}, value, nil, test.allowed)
		})
	}
}

func TestWorkloadClientLabelAdmission(t *testing.T) {
	path := "playbooks/roles/k8s-install-ci-workload-broker/templates/broker-policy.yaml.j2"
	var rules policy
	if err := json.Unmarshal(render(t, path, "ci-workload-client-label"), &rules); err != nil {
		t.Fatal(err)
	}
	programs := compilePolicy(t, rules)
	const label = "ci.blktests.io/workload-client"
	adminGroups := []any{"system:masters", "system:authenticated"}
	controllerGroups := []any{
		"system:serviceaccounts",
		"system:serviceaccounts:kubevirt",
		"system:authenticated",
	}
	namespace := func(name string, labels map[string]any) map[string]any {
		metadata := map[string]any{"name": name, "labels": map[string]any{}}
		if labels != nil {
			metadata["labels"] = labels
		}
		return map[string]any{"kind": "Namespace", "metadata": metadata}
	}
	type testCase struct {
		name        string
		operation   string
		subResource string
		groups      []any
		username    string
		current     map[string]any
		old         map[string]any
		allowed     bool
	}
	cases := []testCase{
		{
			name: "admin adds label on update", operation: "UPDATE",
			groups: adminGroups, username: "system:admin",
			current: namespace("example-agents", map[string]any{label: "true"}),
			old:     namespace("example-agents", nil), allowed: true,
		},
		{
			name: "admin creates labeled namespace", operation: "CREATE",
			groups: adminGroups, username: "system:admin",
			current: namespace("example-agents", map[string]any{label: "true"}), allowed: true,
		},
		{
			name: "controller cannot add label", operation: "UPDATE",
			groups: controllerGroups, username: "system:serviceaccount:kubevirt:kubevirt-controller",
			current: namespace("example-agents", map[string]any{label: "true"}),
			old:     namespace("example-agents", nil), allowed: false,
		},
		{
			name: "non-admin cannot change false to true", operation: "UPDATE",
			groups: controllerGroups, username: "system:serviceaccount:kubevirt:kubevirt-controller",
			current: namespace("example-agents", map[string]any{label: "true"}),
			old:     namespace("example-agents", map[string]any{label: "false"}), allowed: false,
		},
		{
			name: "non-admin cannot create labeled namespace", operation: "CREATE",
			groups: controllerGroups, username: "system:serviceaccount:kubevirt:kubevirt-controller",
			current: namespace("example-agents", map[string]any{label: "true"}), allowed: false,
		},
		{
			name: "non-admin may remove label", operation: "UPDATE",
			groups: controllerGroups, username: "system:serviceaccount:kubevirt:kubevirt-controller",
			current: namespace("example-agents", nil),
			old:     namespace("example-agents", map[string]any{label: "true"}), allowed: true,
		},
		{
			name: "non-admin may edit other label without changing trust", operation: "UPDATE",
			groups: controllerGroups, username: "system:serviceaccount:kubevirt:kubevirt-controller",
			current: namespace("example-agents", map[string]any{label: "true", "example.test/key": "new"}),
			old:     namespace("example-agents", map[string]any{label: "true", "example.test/key": "old"}),
			allowed: true,
		},
		{
			name: "broker creates unlabeled workload namespace", operation: "CREATE",
			groups:   []any{"system:serviceaccounts", "system:serviceaccounts:ci-system", "system:authenticated"},
			username: "system:serviceaccount:ci-system:workload-broker",
			current:  namespace("ci-vm-"+runnerUID, nil), allowed: true,
		},
		{
			name: "admin cannot label kube-system", operation: "CREATE",
			groups: adminGroups, username: "system:admin",
			current: namespace("kube-system", map[string]any{label: "true"}), allowed: false,
		},
		{
			name: "admin cannot label default", operation: "CREATE",
			groups: adminGroups, username: "system:admin",
			current: namespace("default", map[string]any{label: "true"}), allowed: false,
		},
		{
			name: "admin cannot label ci namespace", operation: "CREATE",
			groups: adminGroups, username: "system:admin",
			current: namespace("ci-foo", map[string]any{label: "true"}), allowed: false,
		},
		{
			name: "admin may change other label on reserved namespace", operation: "UPDATE",
			groups: adminGroups, username: "system:admin",
			current: namespace("ci-foo", map[string]any{label: "true", "example.test/key": "new"}),
			old:     namespace("ci-foo", map[string]any{label: "true", "example.test/key": "old"}),
			allowed: true,
		},
		{
			name: "non-admin cannot add label through status", operation: "UPDATE",
			subResource: "status", groups: controllerGroups,
			username: "system:serviceaccount:kubevirt:kubevirt-controller",
			current:  namespace("example-agents", map[string]any{label: "true"}),
			old:      namespace("example-agents", nil), allowed: false,
		},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			request := map[string]any{
				"operation": test.operation,
				"userInfo": map[string]any{
					"username": test.username,
					"groups":   test.groups,
				},
			}
			if test.subResource != "" {
				request["subResource"] = test.subResource
			}
			var old any
			if test.old != nil {
				old = test.old
			}
			checkPolicy(t, rules, programs, request, test.current, old, test.allowed)
		})
	}
}

func TestRunnerContainerAdmission(t *testing.T) {
	path := "playbooks/roles/k8s-install-ci-workload-broker/templates/broker-policy.yaml.j2"
	var rules policy
	if err := json.Unmarshal(render(t, path, "ci-runner-container-count"), &rules); err != nil {
		t.Fatal(err)
	}
	programs := compilePolicy(t, rules)
	for _, count := range []int{1, 2, 4, 5} {
		containers := make([]any, count)
		for i := range containers {
			containers[i] = map[string]any{"name": "fixture"}
		}
		pod := map[string]any{"spec": map[string]any{"containers": containers}}
		checkPolicy(t, rules, programs, map[string]any{}, pod, nil, count <= 4)
	}
}
