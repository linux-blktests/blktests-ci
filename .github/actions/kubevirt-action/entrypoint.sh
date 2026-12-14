#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2025 Western Digital Corporation or its affiliates.
#
# Authors: Dennis Maisenbacher (dennis.maisenbacher@wdc.com)

# Keep downloaded runner tools writable without sudo.
CI_BIN_DIR="${CI_BIN_DIR:-${RUNNER_TEMP:-/tmp}/ci-bin}"
if [[ ":${PATH}:" != *":${CI_BIN_DIR}:"* ]]; then
  PATH="${CI_BIN_DIR}:${PATH}"
fi
export CI_BIN_DIR PATH

# Normalize a Kubernetes-style version string to vMAJOR.MINOR.PATCH.
function _norm_ver() {
  echo "$1" | sed -E 's/^(v[0-9]+\.[0-9]+\.[0-9]+).*/\1/'
}

function get_vm_namespace() {
  python3 /ci/credentials/client.py vm_namespace
}

# Download <url> and install it onto PATH as <name> (executable).
function _install_bin() {
  local tmp
  mkdir -p "$CI_BIN_DIR" || return 1
  tmp=$(mktemp "${CI_BIN_DIR}/.download.XXXXXX") || return 1
  if ! curl -fsSL -o "$tmp" "$1"; then
    rm -f "$tmp"
    return 1
  fi
  if ! install -m 0755 "$tmp" "${CI_BIN_DIR}/$2"; then
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"
}

# In-cluster HTTP cache (deployed by the k8s-install-ci-binary-cache role) that
# serves version-matched kubectl/virtctl/logcli. The default resolves over
# cluster DNS and is covered by the runner pods' NO_PROXY, so it bypasses any
# mitmproxy.
CI_TOOLS_CACHE_URL="http://ci-bin-cache.ci-tools.svc.cluster.local"

# Install <name> from the in-cluster cache onto PATH. Returns non-zero when
# the cache is unreachable or has not populated the binary.
function _install_from_cache() {
  local name="$1" tmp
  mkdir -p "$CI_BIN_DIR" || return 1
  tmp=$(mktemp "${CI_BIN_DIR}/.download.XXXXXX") || return 1
  if ! curl -fsSL -o "$tmp" "${CI_TOOLS_CACHE_URL}/${name}"; then
    rm -f "$tmp"
    return 1
  fi
  if ! install -m 0755 "$tmp" "${CI_BIN_DIR}/${name}"; then
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"
}

# kubectl: served from the cache pre-matched to the live server version. The
# fallback bootstraps from the stable release and then installs the
# server-matched build.
function ensure_kubectl() {
  command -v kubectl >/dev/null 2>&1 && return 0
  _install_from_cache kubectl && return 0
  echo "WARNING: CI binary cache unavailable; downloading kubectl from the internet." >&2
  _install_bin "https://dl.k8s.io/release/$(curl -fsSL https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl" kubectl
  local server
  server="$(_norm_ver "$(kubectl version -o json 2>/dev/null | jq -r '.serverVersion.gitVersion // empty')")"
  [ -n "$server" ] && _install_bin "https://dl.k8s.io/release/${server}/bin/linux/amd64/kubectl" kubectl
}

function resolve_kernel_image_digest() {
  [ -n "${kernel_version:-}" ] || return 0
  if [ -n "${kernel_image_digest:-}" ]; then
    [[ $kernel_image_digest =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "ERROR: kernel_image_digest must be sha256:<64 hex characters>." >&2; return 1; }
    return 0
  fi
  ensure_kubectl
  local digest
  digest=$(kubectl get configmap "${KERNEL_DIGEST_CONFIGMAP:-kernel-image-digests}" \
    -n "${KERNEL_DIGEST_NAMESPACE:-gh-runner-kernel-builder}" -o json |
    jq -r --arg k "$kernel_version" '.data[$k] // empty') || digest=''
  if [[ ! $digest =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "ERROR: kernel_version '${kernel_version}' has no trusted digest. Pass kernel_image_digest from kernel-build-action, or use a tag the nightly build publishes, such as linus-master." >&2
    return 1
  fi
  export kernel_image_digest="$digest"
}

# virtctl: served from the cache pre-matched to the observed KubeVirt version.
# The fallback queries the cluster and downloads the matching GitHub release.
function ensure_virtctl() {
  command -v virtctl >/dev/null 2>&1 && return 0
  _install_from_cache virtctl && return 0
  echo "WARNING: CI binary cache unavailable; downloading virtctl from the internet." >&2
  local cluster
  cluster="$(kubectl get kubevirt.kubevirt.io/kubevirt -n kubevirt -o=jsonpath='{.status.observedKubeVirtVersion}' 2>/dev/null || true)"
  [ -n "$cluster" ] && _install_bin "https://github.com/kubevirt/kubevirt/releases/download/${cluster}/virtctl-${cluster}-linux-amd64" virtctl
}

# logcli is pinned (no cluster dependency). Prefer the cache, fall back to the
# pinned GitHub release.
function ensure_logcli() {
  command -v logcli >/dev/null 2>&1 && return 0
  _install_from_cache logcli && return 0
  echo "WARNING: CI binary cache unavailable; downloading logcli from the internet." >&2
  local tmp_zip tmp_dir
  mkdir -p "$CI_BIN_DIR" || return 1
  tmp_zip=$(mktemp "${CI_BIN_DIR}/.logcli.XXXXXX") || return 1
  tmp_dir=$(mktemp -d "${CI_BIN_DIR}/.logcli.XXXXXX") || {
    rm -f "$tmp_zip"
    return 1
  }
  if ! curl -fsSL -o "$tmp_zip" "https://github.com/grafana/loki/releases/download/${LOGCLI_VERSION:-v3.6.2}/logcli-linux-amd64.zip"; then
    rm -f "$tmp_zip"
    rm -rf "$tmp_dir"
    return 1
  fi
  if ! unzip -o "$tmp_zip" -d "$tmp_dir"; then
    rm -f "$tmp_zip"
    rm -rf "$tmp_dir"
    return 1
  fi
  if ! install -m 0755 "${tmp_dir}/logcli-linux-amd64" "${CI_BIN_DIR}/logcli"; then
    rm -f "$tmp_zip"
    rm -rf "$tmp_dir"
    return 1
  fi
  rm -f "$tmp_zip"
  rm -rf "$tmp_dir"
}

function _ensure_runner_tools() {
  local tool
  local -a missing=() packages=()
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
  done
  ((${#missing[@]} == 0)) && return 0

  if sudo -n true >/dev/null 2>&1; then
    for tool in "${missing[@]}"; do
      case "$tool" in
        j2) packages+=(j2cli) ;;
        jq | unzip) packages+=("$tool") ;;
      esac
    done
    sudo apt-get update || return 1
    sudo apt-get -y install curl "${packages[@]}"
    return
  fi

  printf 'ERROR: missing runner tools: %s. Use the blktests-arc-runner image.\n' \
    "${missing[*]}" >&2
  return 1
}

function _append_ci_bin_dir() {
  if [[ -n ${GITHUB_PATH:-} ]]; then
    printf '%s\n' "$CI_BIN_DIR" >> "$GITHUB_PATH"
  fi
}

function install_requirements() {
  # Keep apt-get for stock images that still permit passwordless sudo.
  _ensure_runner_tools j2 unzip jq || return 1
  ensure_kubectl
  ensure_virtctl
  ensure_logcli
  _append_ci_bin_dir
}

function install_build_requirements() {
  _ensure_runner_tools j2 jq || return 1
  ensure_kubectl
  _append_ci_bin_dir
}

function resolve_host_devices() {
  function _trim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    printf '%s' "${s%"${s##*[![:space:]]}"}"
  }

  local devices_json="[]"
  local input_devices="$(_trim "${INPUT_HOST_DEVICES:-}")"

  if [ -n "$input_devices" ]; then
    local -a alternatives=()
    local remaining="$input_devices"
    local alternative
    while [[ "$remaining" == *'||'* ]]; do
      alternative="$(_trim "${remaining%%||*}")"
      if [ -z "$alternative" ]; then
        echo "ERROR: host_devices alternatives must not be empty." >&2
        return 1
      fi
      alternatives+=("$alternative")
      remaining="${remaining#*||}"
    done
    alternative="$(_trim "$remaining")"
    if [ -z "$alternative" ]; then
      echo "ERROR: host_devices alternatives must not be empty." >&2
      return 1
    fi
    alternatives+=("$alternative")

    local offered_set=false
    local offered_devices="${CI_HOST_DEVICE_TYPES:-}"
    local offered_display="$(_trim "$offered_devices")"
    if [ -z "$offered_display" ]; then
      offered_display="none"
    fi
    local -A offered_types=()
    if [[ ${CI_HOST_DEVICE_TYPES+x} ]]; then
      offered_set=true
      local -a offered_list=()
      IFS=',' read -ra offered_list <<< "$offered_devices"
      for dev in "${offered_list[@]}"; do
        dev="$(_trim "$dev")"
        [ -z "$dev" ] && continue
        offered_types["$dev"]=1
      done
    fi

    local selected_devices
    local selected_devices_json
    local found=false
    for alternative in "${alternatives[@]}"; do
      local matches=true
      local candidate_json="["
      local first=true
      local -A device_counters=()
      local -a devices=()
      IFS=',' read -ra devices <<< "$alternative"
      for dev in "${devices[@]}"; do
        dev="$(_trim "$dev")"
        [ -z "$dev" ] && continue
        if [[ ! $dev =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ || ${#dev} -gt 63 ]]; then
          echo "ERROR: host device names must be DNS labels." >&2
          return 1
        fi
        if [ "$offered_set" = true ] && [ -z "${offered_types[$dev]:-}" ]; then
          matches=false
        fi
        local count=${device_counters[$dev]:-0}
        device_counters[$dev]=$((count + 1))
        local name="${dev}-${count}"
        if [ "$first" = true ]; then
          first=false
        else
          candidate_json+=","
        fi
        candidate_json+="{\"name\":\"${name}\",\"deviceName\":\"devices.kubevirt.io/${dev}\"}"
      done
      candidate_json+="]"
      if [ "$found" = false ] && [ "$matches" = true ] && \
          { [ "$offered_set" = true ] || [ "${#alternatives[@]}" -eq 1 ]; }; then
        selected_devices="$alternative"
        selected_devices_json="$candidate_json"
        found=true
      fi
    done

    if [ "$offered_set" = false ] && [ "${#alternatives[@]}" -gt 1 ]; then
      echo "ERROR: host_devices has alternatives, but the runner does not report its device types (CI_HOST_DEVICE_TYPES)." >&2
      return 1
    fi
    if [ "$found" = false ]; then
      echo "ERROR: no host_devices alternative is available. Alternatives: ${input_devices}; offered types: ${offered_display}." >&2
      return 1
    fi
    if [ "$offered_set" = true ]; then
      echo "Selected host devices: ${selected_devices} (offered: ${offered_display})"
    fi
    devices_json="$selected_devices_json"
  fi

  export host_devices="${devices_json}"
  echo "Resolved host devices: ${host_devices}"
}

# Print concise scheduling/boot diagnostics for the current VM to the step log.
# Called when the VM never becomes ready so the reason (Unschedulable, image
# pull error, boot hang, ...) is visible inline; the full guest serial console
# is still collected separately by the always() extract_dmesg_logs step.
function dump_vm_diagnostics() {
  echo "===== diagnostics for ${vm_name} ====="
  kubectl describe vm "${vm_name}" -n "$vm_namespace" || true
  kubectl describe vmi "${vm_name}" -n "$vm_namespace" || true
  local vmi_uid pod
  vmi_uid=$(kubectl get vmi "${vm_name}" -n "$vm_namespace" -o jsonpath='{.metadata.uid}' 2>/dev/null || true)
  if [ -n "${vmi_uid}" ]; then
    pod=$(kubectl get pods -l kubevirt.io/created-by="${vmi_uid}" -n "$vm_namespace" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    if [ -n "${pod}" ]; then
      kubectl describe pod "${pod}" -n "$vm_namespace" || true
    fi
  fi
}

function create_vm() {
  local runner_uid
  runner_uid=$(bash "$(dirname "$0")/runner-identity.sh") || {
    echo "ERROR: a pod-bound runner credential is required." >&2
    return 1
  }
  if [ ! -f ./identity ]; then
    ssh-keygen -b 2048 -t rsa -f ./identity -q -N ""
  fi
  export vm_ssh_authorized_keys=$(cat ./identity.pub | xargs)
  export kernel_version="${INPUT_KERNEL_VERSION:-}"
  export kernel_image_digest="${INPUT_KERNEL_IMAGE_DIGEST:-}"

  if [[ -n $kernel_image_digest ]]; then
    [[ -n $kernel_version ]] || {
      echo "ERROR: kernel_image_digest requires kernel_version." >&2
      return 1
    }
  fi

  if [ "${guest_os}" = "freebsd" ] && [ -n "${kernel_version}" ]; then
    echo "ERROR: kernel_version is not supported for FreeBSD guests (custom kernels are Linux-only); got '${kernel_version}'." >&2
    return 1
  fi
  resolve_kernel_image_digest

  mitmproxy_ca_cert_path="${MITMPROXY_CA_CERT_PATH:-/etc/ssl/certs/mitmproxy-ca-cert.pem}"
  if [ -f "$mitmproxy_ca_cert_path" ]; then
    export mitmproxy_ca_cert=$(cat "$mitmproxy_ca_cert_path")
  fi

  resolve_host_devices

  # Render the init script and create a ConfigMap for the VM to consume. j2
  # with no data file renders from the exported environment (e.g. distro,
  # vm_user, kernel_version, mitmproxy_ca_cert). Linux guests mount the
  # ConfigMap via virtiofs.
  if [ "${guest_os}" = "freebsd" ]; then
    j2 ${TEMPLATES_DIR}/vm-init-freebsd.sh.j2 -o init.sh
    # FreeBSD has no virtio-fs, so the ConfigMap becomes the NoCloud "cidata"
    # disk (see vm.yaml.j2) and has to carry user-data and meta-data. nuageinit
    # unmounts that disk before runcmd runs, so write_files copies the script
    # out while it is still mounted. bootcmd would be the natural fit, but the
    # nuageinit in FreeBSD 15.1 silently ignores it.
    script_b64="$(base64 -w0 init.sh)"
    cat > user-data << EOF
#cloud-config
users:
  - name: ${vm_user}
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    shell: /bin/sh
    ssh_authorized_keys:
      - ${vm_ssh_authorized_keys}
write_files:
  - path: /root/init.sh
    permissions: "0755"
    encoding: base64
    content: ${script_b64}
runcmd:
  - "/bin/sh /root/init.sh"
EOF
    printf 'instance-id: %s\nlocal-hostname: %s\n' "${vm_name}" "${vm_name}" > meta-data
    kubectl create configmap ${vm_name}-cloud-init -n "$vm_namespace" \
      --from-file=user-data=user-data \
      --from-file=meta-data=meta-data \
      --dry-run=client -o json |
      jq --arg uid "$runner_uid" '.metadata.labels["ci.blktests.io/runner-uid"]=$uid' |
      kubectl create -n "$vm_namespace" -f -
  else
    j2 ${TEMPLATES_DIR}/vm-init.sh.j2 -o init.sh
    kubectl create configmap "${vm_name}-cloud-init" -n "$vm_namespace" --from-file=init.sh=init.sh --dry-run=client -o json |
      jq --arg uid "$runner_uid" '.metadata.labels["ci.blktests.io/runner-uid"]=$uid' |
      kubectl create -n "$vm_namespace" -f -
  fi

  # Write YAML data file for VM template rendering (host_devices is a JSON
  # array which is valid YAML, so j2 parses it into a native list of dicts)
  cat > vm-data.yaml << EOF
vm_name: "${vm_name}"
runner_uid: "${runner_uid}"
architecture: "${architecture}"
kernel_version: "${kernel_version}"
kernel_image_digest: "${kernel_image_digest}"
vm_ssh_authorized_keys: "${vm_ssh_authorized_keys}"
host_devices: ${host_devices}
container_disk_image: "${container_disk_image}"
distro: "${distro}"
vm_user: "${vm_user}"
root_device: "${root_device}"
root_flags: "${root_flags}"
guest_os: "${guest_os}"
EOF

  # Render and create VM
  j2 ${TEMPLATES_DIR}/vm.yaml.j2 vm-data.yaml -o vm.yml
  kubectl create -n "$vm_namespace" -f vm.yml
  # EFI/OVMF boot plus enumeration of a passed-through HBA option ROM makes
  # host-device VMs noticeably slower to reach "Running"; the previous 300s was
  # too tight and produced intermittent "timed out waiting for Running"
  # failures. Give them more headroom (overridable via VM_RUNNING_TIMEOUT).
  local running_timeout="${VM_RUNNING_TIMEOUT:-600}"
  if ! kubectl wait vm ${vm_name} -n "$vm_namespace" --for=jsonpath='{.status.printableStatus}'=Running --timeout="${running_timeout}s"; then
    echo "ERROR: ${vm_name} did not reach Running within ${running_timeout}s." >&2
    dump_vm_diagnostics || true
    return 1
  fi
  # Wait for the guest to finish provisioning. cloud-init/init.sh touches
  # /vm-ready on success (or /vm-init-failed on error). This loop used to be
  # unbounded, so a VM that never became reachable (firmware/boot hang) or whose
  # init stalled would spin here until the 1200-minute job timeout -- i.e. hang
  # for ~20h. Bound it with a deadline instead: on timeout (or an init failure)
  # dump diagnostics and fail the step, so the always() cleanup/log-collection
  # steps run and the job ends promptly. Tune with VM_READY_TIMEOUT (seconds).
  local ready_timeout="${VM_READY_TIMEOUT:-1200}"
  local ready_deadline=$(( SECONDS + ready_timeout ))
  while true; do
    local rc=0
    virtctl ssh -n "$vm_namespace" ${vm_user}@vmi/${vm_name} "${ssh_options[@]}" \
      --command='test -f /vm-ready && exit 0; test -f /vm-init-failed && exit 3; exit 2' || rc=$?
    [ "${rc}" -eq 0 ] && break
    if [ "${rc}" -eq 3 ]; then
      echo "ERROR: guest provisioning failed; /vm-init-failed present in ${vm_name}:" >&2
      virtctl ssh -n "$vm_namespace" ${vm_user}@vmi/${vm_name} "${ssh_options[@]}" --command='cat /vm-init-failed' || true
      dump_vm_diagnostics || true
      return 1
    fi
    if [ "${SECONDS}" -ge "${ready_deadline}" ]; then
      echo "ERROR: ${vm_name} not ready within ${ready_timeout}s (guest unreachable or init stuck)." >&2
      dump_vm_diagnostics || true
      return 1
    fi
    echo "Waiting for VM to be up and running (timeout in $(( ready_deadline - SECONDS ))s)"
    sleep 10
  done
}

function exec_vm() {
  if [ "$#" -ne 1 ]; then
    echo "usage: exec_vm <command>" >&2
    return 1
  fi
  local run_cmds="$1"
  # Linux guests export the test devices and the proxy via /etc/environment
  # (pam_env). FreeBSD has no equivalent, so source the file the guest wrote
  # them to.
  # NOTE: blktests is not designed for execution on FreeBSD. The purpose of
  # this feature is to test integration with applications such as nvme-cli.
  if [ "${guest_os}" = "freebsd" ]; then
    run_cmds="set -a; . /etc/ci-devices.env; set +a
${run_cmds}"
  fi
  virtctl ssh -n "$vm_namespace" ${vm_user}@vmi/${vm_name} "${ssh_options[@]}" --command="${run_cmds}"
}

function run_ssh_cmds() {
  create_vm
  exec_vm "${INPUT_RUN_CMDS}"
}

function copy_to_vm() {
  if [ "$#" -ne 2 ] || [ -z "${1:-}" ] || [ -z "${2:-}" ]; then
    echo "usage: copy_to_vm <local path> <vm path>" >&2
    return 1
  fi
  local local_path="$1" vm_path="$2"
  virtctl scp -n "$vm_namespace" "${ssh_options[@]}" -r \
    "$local_path" "${vm_user}@vmi/${vm_name}:${vm_path}"
}

function copy_from_vm() {
  if [ "$#" -ne 2 ] || [ -z "${1:-}" ] || [ -z "${2:-}" ]; then
    echo "usage: copy_from_vm <vm path> <local path>" >&2
    return 1
  fi
  local vm_path="$1" local_path="$2"
  virtctl scp -n "$vm_namespace" "${ssh_options[@]}" -r \
    "${vm_user}@vmi/${vm_name}:${vm_path}" "$local_path"
}

function extract_test_artifacts_for_upload() {
  if [ -z "$1" ]; then
    echo "Error: The VM directory to upload must be specified."
    return 1
  fi
  vm_artifact_upload_dir="$1"
  rm -rf artifacts
  mkdir artifacts
  copy_from_vm "/home/${vm_user}/${vm_artifact_upload_dir}" artifacts
}

function extract_kernel_artifacts() {
  # The kernel artifacts are uploaded once per job: only the step that
  # extracts them sets the "extracted" output.
  if [ -z "${INPUT_KERNEL_VERSION:-}" ]; then
    echo "No kernel_version supplied; skipping kernel artifact extraction."
    return 0
  fi
  export kernel_version="${INPUT_KERNEL_VERSION}"
  export kernel_image_digest="${INPUT_KERNEL_IMAGE_DIGEST:-}"
  resolve_kernel_image_digest
  dir="${KERNEL_ARTIFACTS_DIR:-${HOME}/kernel-artifacts}"
  if [[ -d "$dir" ]]; then
    if [[ -f "$dir/boot/vmlinux-${kernel_version}" ]]; then
      echo "Kernel artifacts already extracted. Skipping..."
      return 0
    fi
  else
    mkdir -p -- "$dir"
  fi

  registry_extract \
    "${KERNEL_IMAGE_REGISTRY_URL:-http://registry-service.docker-registry.svc.cluster.local}" \
    linux-kernel-containerdisk \
    "$kernel_image_digest" \
    "$dir" boot

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "extracted=true" >> "$GITHUB_OUTPUT"
  fi
}

function extract_dmesg_logs() {
  rm -rf dmesg-logs
  mkdir dmesg-logs
  kubectl describe vmi $vm_name -n "$vm_namespace" > ./dmesg-logs/vmi-description.log
  save_vm_console ./dmesg-logs/dmesg.log
}

function save_vm_console() {
  if [ "$#" -ne 1 ] || [ -z "${1:-}" ]; then
    echo "usage: save_vm_console <destination file>" >&2
    return 1
  fi
  local destination_file="$1" vmi_uid log_pod_name
  vmi_uid=$(kubectl get vmi "${vm_name}" -n "$vm_namespace" -o jsonpath='{.metadata.uid}')
  log_pod_name=$(kubectl get pods -l kubevirt.io/created-by="${vmi_uid}" -n "$vm_namespace" -o jsonpath='{.items[0].metadata.name}')
  python3 /ci/credentials/client.py logs "$log_pod_name" "$destination_file"
}

function cleanup_vm() {
  kubectl delete -f vm.yml -n "$vm_namespace"
  kubectl delete configmap ${vm_name}-cloud-init -n "$vm_namespace" --ignore-not-found=true
}

set -euxo pipefail
source "$(dirname "$0")/vars.sh"
source "$(dirname "$0")/registry.sh"

# Directory holding the KubeVirt VM Jinja2 templates. Defaults to the in-repo
# path used by the GitHub composite action; the kubevirt runner image consumed
# by GitLab CI overrides it via the TEMPLATES_DIR environment variable.
TEMPLATES_DIR="${TEMPLATES_DIR:-$(dirname "$0")/../../../playbooks/roles/k8s-install-kubevirt-actions-runner-controller/templates}"

case "$1" in
  install_requirements)
    vm_namespace="$(get_vm_namespace)"
    install_requirements
    ;;
  install_build_requirements)
    vm_namespace="$(get_vm_namespace)"
    install_build_requirements
    ;;
  run_ssh_cmds)
    vm_namespace="$(get_vm_namespace)"
    run_ssh_cmds
    ;;
  extract_test_artifacts_for_upload)
    vm_namespace="$(get_vm_namespace)"
    extract_test_artifacts_for_upload "$2"
    ;;
  extract_kernel_artifacts)
    vm_namespace="$(get_vm_namespace)"
    extract_kernel_artifacts
    ;;
  extract_dmesg_logs)
    vm_namespace="$(get_vm_namespace)"
    extract_dmesg_logs
    ;;
  cleanup_vm)
    vm_namespace="$(get_vm_namespace)"
    cleanup_vm
    ;;
  create_vm)
    vm_namespace="$(get_vm_namespace)"
    create_vm "${@:2}"
    ;;
  exec_vm)
    vm_namespace="$(get_vm_namespace)"
    exec_vm "${@:2}"
    ;;
  copy_to_vm)
    vm_namespace="$(get_vm_namespace)"
    copy_to_vm "${@:2}"
    ;;
  copy_from_vm)
    vm_namespace="$(get_vm_namespace)"
    copy_from_vm "${@:2}"
    ;;
  save_vm_console)
    vm_namespace="$(get_vm_namespace)"
    save_vm_console "${@:2}"
    ;;
  *)
    echo "Unknown action $1"
    exit 1
    ;;
esac
