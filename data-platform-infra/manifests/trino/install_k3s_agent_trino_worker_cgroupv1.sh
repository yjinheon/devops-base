#!/usr/bin/env bash
set -euo pipefail

# k3s agent installer pinned to a cgroup v1-compatible release for Trino workers.
#
# Kubernetes/k3s defaults assume cgroup v2 on modern hosts. On hosts still booted
# with the legacy cgroup v1 hierarchy (e.g. older kernels, or systemd started with
# systemd.unified_cgroup_hierarchy=0) you want a k3s version whose embedded kubelet
# still treats cgroup v1 as a first-class, non-maintenance path. This script pins
# such a version by default and refuses to run on a host that has already moved to
# cgroup v2 unless you explicitly override --allow-cgroupv2.

SERVER_URL="${K3S_URL:-https://121.189.17.250:6443}"
NODE_NAME="${K3S_NODE_NAME:-trino-worker-02}"
NODE_LABEL="${K3S_NODE_LABEL:-workload=trino}"
NODE_TAINT="${K3S_NODE_TAINT:-dedicated=trino:NoSchedule}"
# Match trino-worker-01, which already runs this version on CentOS 7 (cgroup v1).
# server ma-tasonkr is v1.35.4+k3s1, so this agent is within a 1-minor skew.
INSTALL_CHANNEL="${INSTALL_K3S_CHANNEL:-stable}"
INSTALL_VERSION="${INSTALL_K3S_VERSION:-v1.34.8+k3s1}"
TOKEN="${K3S_TOKEN:-}"
ALLOW_CGROUPV2=0
DRY_RUN=0
# get.k3s.io installs the k3s-selinux policy RPM via yum on RPM-based hosts.
# On hosts whose yum repos are broken (e.g. an unreachable internal Cloudera
# mirror), that step fails even though k3s itself does not need yum. Skip it
# when SELinux is disabled or permissive.
SKIP_SELINUX_RPM=0

usage() {
  cat <<'EOF'
Install this host as a tainted k3s agent node for Trino workers, pinned to a
cgroup v1-compatible k3s release.

Usage:
  sudo K3S_TOKEN='<node-token>' manifests/trino/install_k3s_agent_trino_worker_cgroupv1.sh
  sudo manifests/trino/install_k3s_agent_trino_worker_cgroupv1.sh --token '<node-token>'

Options:
  --token TOKEN         k3s node token from /var/lib/rancher/k3s/server/node-token on the server node
  --server-url URL     k3s server URL, default: https://121.189.17.250:6443
  --node-name NAME     node name, default: trino-worker-02
  --node-label LABEL   node label, default: workload=trino
  --node-taint TAINT   node taint, default: dedicated=trino:NoSchedule
  --channel CHANNEL    k3s install channel, default: stable
  --version VERSION    k3s version, default: v1.34.8+k3s1 (matches trino-worker-01 on cgroup v1)
  --allow-cgroupv2     do not abort if the host is running cgroup v2
  --skip-selinux-rpm   do not install the k3s-selinux RPM (use when yum repos are
                       broken; only safe if SELinux is Disabled or Permissive)
  --dry-run            print the install command without executing it
  -h, --help           show this help

This script intentionally taints the node so Traefik, ServiceLB, and ordinary
workloads do not schedule onto the new node unless they explicitly tolerate:
  dedicated=trino:NoSchedule
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
  --token)
    TOKEN="${2:-}"
    shift 2
    ;;
  --server-url)
    SERVER_URL="${2:-}"
    shift 2
    ;;
  --node-name)
    NODE_NAME="${2:-}"
    shift 2
    ;;
  --node-label)
    NODE_LABEL="${2:-}"
    shift 2
    ;;
  --node-taint)
    NODE_TAINT="${2:-}"
    shift 2
    ;;
  --channel)
    INSTALL_CHANNEL="${2:-}"
    shift 2
    ;;
  --version)
    INSTALL_VERSION="${2:-}"
    shift 2
    ;;
  --allow-cgroupv2)
    ALLOW_CGROUPV2=1
    shift
    ;;
  --skip-selinux-rpm)
    SKIP_SELINUX_RPM=1
    shift
    ;;
  --dry-run)
    DRY_RUN=1
    shift
    ;;
  -h | --help)
    usage
    exit 0
    ;;
  *)
    echo "unknown argument: $1" >&2
    usage >&2
    exit 2
    ;;
  esac
done

# Detect the active cgroup hierarchy.
# cgroup v2 (unified): /sys/fs/cgroup is a cgroup2 filesystem.
# cgroup v1 (legacy):  /sys/fs/cgroup is tmpfs with per-controller subdirs.
detect_cgroup_version() {
  if [[ -f /sys/fs/cgroup/cgroup.controllers ]]; then
    echo "v2"
  else
    echo "v1"
  fi
}

CGROUP_VERSION="$(detect_cgroup_version)"
echo "Detected cgroup hierarchy: ${CGROUP_VERSION}"

if [[ "${CGROUP_VERSION}" == "v2" && "${ALLOW_CGROUPV2}" != "1" ]]; then
  cat >&2 <<EOF
This host is running cgroup v2, but this script is meant for cgroup v1 hosts.

If you really want to proceed on cgroup v2, re-run with --allow-cgroupv2,
or use the standard installer (install_k3s_agent_trino_worker.sh) instead.

To switch a host back to cgroup v1, add to the kernel cmdline and reboot:
  systemd.unified_cgroup_hierarchy=0
EOF
  exit 1
fi

if [[ -z "${TOKEN}" ]]; then
  echo "K3S_TOKEN is required. Get it from the k3s server:" >&2
  echo "  sudo cat /var/lib/rancher/k3s/server/node-token" >&2
  exit 2
fi

INSTALL_EXEC=(
  agent
  --node-name "${NODE_NAME}"
  --node-label "${NODE_LABEL}"
  --node-taint "${NODE_TAINT}"
)

SKIP_SELINUX_RPM_FLAG=false
if [[ "${SKIP_SELINUX_RPM}" == "1" ]]; then
  SKIP_SELINUX_RPM_FLAG=true
  SELINUX_MODE="unknown"
  if command -v getenforce >/dev/null 2>&1; then
    SELINUX_MODE="$(getenforce 2>/dev/null || echo unknown)"
  fi
  if [[ "${SELINUX_MODE}" == "Enforcing" ]]; then
    echo "SELinux is Enforcing; skipping the k3s-selinux RPM would break the agent." >&2
    echo "Fix the yum repos (or set SELinux to permissive) instead of using --skip-selinux-rpm." >&2
    exit 1
  fi
  echo "Skipping k3s-selinux RPM install (SELinux: ${SELINUX_MODE})."
fi

echo "Installing k3s agent with:"
printf '  K3S_URL=%q\n' "${SERVER_URL}"
printf '  K3S_NODE_NAME=%q\n' "${NODE_NAME}"
printf '  INSTALL_K3S_CHANNEL=%q\n' "${INSTALL_CHANNEL}"
printf '  INSTALL_K3S_VERSION=%q\n' "${INSTALL_VERSION}"
printf '  cgroup=%q\n' "${CGROUP_VERSION}"
printf '  INSTALL_K3S_SKIP_SELINUX_RPM=%q\n' "${SKIP_SELINUX_RPM_FLAG}"
printf '  INSTALL_K3S_EXEC='
printf '%q ' "${INSTALL_EXEC[@]}"
printf '\n'

if [[ "${DRY_RUN}" == "1" ]]; then
  echo "dry-run only; not installing."
  exit 0
fi

if [[ ${EUID} -ne 0 ]]; then
  echo "run as root, for example: sudo K3S_TOKEN='<node-token>' $0" >&2
  exit 2
fi

if systemctl list-unit-files k3s.service >/dev/null 2>&1; then
  echo "k3s server service exists on this host; refusing to install agent here." >&2
  exit 1
fi

if systemctl list-unit-files k3s-agent.service >/dev/null 2>&1; then
  echo "k3s-agent service already exists. Current status:" >&2
  systemctl status k3s-agent --no-pager || true
  exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "curl command not found" >&2
  exit 1
fi

echo "Checking k3s server reachability: ${SERVER_URL}/ping"
curl -kfsS "${SERVER_URL}/ping" >/dev/null

curl -sfL https://get.k3s.io |
  K3S_URL="${SERVER_URL}" \
    K3S_TOKEN="${TOKEN}" \
    INSTALL_K3S_CHANNEL="${INSTALL_CHANNEL}" \
    INSTALL_K3S_VERSION="${INSTALL_VERSION}" \
    INSTALL_K3S_EXEC="${INSTALL_EXEC[*]}" \
    INSTALL_K3S_SKIP_SELINUX_RPM="${SKIP_SELINUX_RPM_FLAG}" \
    INSTALL_K3S_SELINUX_WARN="${SKIP_SELINUX_RPM_FLAG}" \
    sh -

systemctl enable --now k3s-agent
systemctl status k3s-agent --no-pager

cat <<EOF

k3s agent (cgroup ${CGROUP_VERSION}) install requested.

Verify from the k3s server or any kubectl host:
  kubectl get nodes -o wide
  kubectl describe node ${NODE_NAME} | grep -A5 Taints
  kubectl -n kube-system get pods -o wide | grep ${NODE_NAME} || true

Confirm the kubelet picked up cgroup v1 on this host:
  sudo grep -i cgroup /var/lib/rancher/k3s/agent/logs/* 2>/dev/null || journalctl -u k3s-agent | grep -i cgroup

Expected:
  ${NODE_NAME} is Ready
  Taint includes ${NODE_TAINT}
  Traefik/ServiceLB pods are not scheduled on ${NODE_NAME} unless explicitly tolerated
EOF
