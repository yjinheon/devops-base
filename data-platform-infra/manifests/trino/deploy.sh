#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

RELEASE_NAME="${RELEASE_NAME:-trino}"
NAMESPACE="${NAMESPACE:-trino}"
CHART="${CHART:-trino/trino}"
CHART_VERSION="${CHART_VERSION:-1.42.2}"
VALUES_FILE="${VALUES_FILE:-${SCRIPT_DIR}/values.yaml}"

if ! command -v helm >/dev/null 2>&1; then
  echo "helm command not found" >&2
  exit 1
fi

if ! command -v kubectl >/dev/null 2>&1; then
  echo "kubectl command not found" >&2
  exit 1
fi

if [[ ! -f "${VALUES_FILE}" ]]; then
  echo "values file not found: ${VALUES_FILE}" >&2
  exit 1
fi

if [[ "${SKIP_DATABASE_SECRET_SYNC:-0}" != "1" ]]; then
  NAMESPACE="${NAMESPACE}" "${SCRIPT_DIR}/sync-secret.sh"
fi

helm upgrade --install "${RELEASE_NAME}" "${CHART}" \
  --version "${CHART_VERSION}" \
  --namespace "${NAMESPACE}" \
  --create-namespace \
  -f "${VALUES_FILE}"

if [[ "${SKIP_HOST_ALIASES_PATCH:-0}" != "1" ]]; then
  kubectl -n "${NAMESPACE}" patch deploy "${RELEASE_NAME}-coordinator" "${RELEASE_NAME}-worker" \
    --type merge \
    -p '{"spec":{"template":{"spec":{"hostAliases":[{"ip":"10.147.1.17","hostnames":["hadoop-ms01"]},{"ip":"10.147.1.125","hostnames":["kr-hadoop01"]}]}}}}'
fi

if [[ "${SKIP_ROLLOUT_WAIT:-0}" != "1" ]]; then
  kubectl -n "${NAMESPACE}" rollout status "deploy/${RELEASE_NAME}-coordinator"
  kubectl -n "${NAMESPACE}" rollout status "deploy/${RELEASE_NAME}-worker"
fi
