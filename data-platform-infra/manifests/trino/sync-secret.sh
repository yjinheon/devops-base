#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

ENV_FILE="${ENV_FILE:-${REPO_ROOT}/.env}"
NAMESPACE="${NAMESPACE:-trino}"
SECRET_NAME="${SECRET_NAME:-trino-database-secrets}"

required_keys=(
  TMA_MARIADB_USER
  TMA_MARIADB_PASSWORD
  TMA_MARIADB_HOST
  TMA_MARIADB_PORT
  CLICKHOUSE_USER
  CLICKHOUSE_PASSWORD
  CLICKHOUSE_HOST
  CLICKHOUSE_PORT
  CLICKHOUSE_SECURE
)

if ! command -v kubectl >/dev/null 2>&1; then
  echo "kubectl command not found" >&2
  exit 1
fi

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "env file not found: ${ENV_FILE}" >&2
  exit 1
fi

for key in "${required_keys[@]}"; do
  match_count="$(grep -Ec "^${key}=" "${ENV_FILE}" || true)"
  if [[ "${match_count}" == "0" ]]; then
    echo "missing required .env key: ${key}" >&2
    exit 1
  fi
  if [[ "${match_count}" != "1" ]]; then
    echo "duplicate required .env key: ${key}" >&2
    exit 1
  fi
done

filtered_env="$(mktemp)"
trap 'rm -f "${filtered_env}"' EXIT
chmod 600 "${filtered_env}"

for key in "${required_keys[@]}"; do
  grep -E "^${key}=" "${ENV_FILE}" >>"${filtered_env}"
done

kubectl create namespace "${NAMESPACE}" \
  --dry-run=client \
  -o yaml | kubectl apply -f -

kubectl create secret generic "${SECRET_NAME}" \
  --namespace "${NAMESPACE}" \
  --from-env-file="${filtered_env}" \
  --dry-run=client \
  -o yaml | kubectl apply -f -

echo "secret ${NAMESPACE}/${SECRET_NAME} synchronized"
