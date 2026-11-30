#!/usr/bin/env bash
set -euo pipefail

SERVER_URL="${K3S_URL:-https://121.189.17.250:6443}"
NODE_NAME="${K3S_NODE_NAME:-trino-worker-02}"
NODE_LABEL="${K3S_NODE_LABEL:-workload=trino}"
NODE_TAINT="${K3S_NODE_TAINT:-dedicated=trino:NoSchedule}"
INSTALL_CHANNEL="${INSTALL_K3S_CHANNEL:-stable}"
INSTALL_VERSION="${INSTALL_K3S_VERSION:-v1.34.8+k3s1}"
TOKEN="${K3S_TOKEN:-}"
DRY_RUN=0

usage() {
  cat <<'EOF'
Install this host as a tainted k3s agent node for Trino workers.

Run on the 10.147.1.126 server.

Usage:
  sudo K3S_TOKEN='<node-token>' manifests/trino/install_k3s_agent_trino_worker.sh
  sudo manifests/trino/install_k3s_agent_trino_worker.sh --token '<node-token>'

Options:
  --token TOKEN         k3s node token from /var/lib/rancher/k3s/server/node-token on the server node
  --server-url URL     k3s server URL, default: https://121.189.17.250:6443
  --node-name NAME     node name, default: trino-worker-01
  --node-label LABEL   node label, default: workload=trino
  --node-taint TAINT   node taint, default: dedicated=trino:NoSchedule
  --channel CHANNEL    k3s install channel, default: stable
  --version VERSION    k3s version, default: v1.34.8+k3s1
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

echo "Installing k3s agent with:"
printf '  K3S_URL=%q\n' "${SERVER_URL}"
printf '  K3S_NODE_NAME=%q\n' "${NODE_NAME}"
printf '  INSTALL_K3S_CHANNEL=%q\n' "${INSTALL_CHANNEL}"
printf '  INSTALL_K3S_VERSION=%q\n' "${INSTALL_VERSION}"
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
    sh -

systemctl enable --now k3s-agent
systemctl status k3s-agent --no-pager

cat <<EOF

k3s agent install requested.

Verify from the k3s server or any kubectl host:
  kubectl get nodes -o wide
  kubectl describe node ${NODE_NAME} | grep -A5 Taints
  kubectl -n kube-system get pods -o wide | grep ${NODE_NAME} || true

Expected:
  ${NODE_NAME} is Ready
  Taint includes ${NODE_TAINT}
  Traefik/ServiceLB pods are not scheduled on ${NODE_NAME} unless explicitly tolerated
EOF
