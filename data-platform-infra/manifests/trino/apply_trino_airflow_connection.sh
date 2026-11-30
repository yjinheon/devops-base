#!/usr/bin/env bash
# Patch the Airflow Kubernetes Secret with conn_id=trino_default and refresh Airflow pods.
# For immediate one-off updates, prefer manifests/trino/upsert_trino_airflow_connection.sh.
#
# Usage:
#   TRINO_HOST=121.189.17.250 TRINO_PORT=30080 TRINO_USER=admin \
#   TRINO_CATALOG=iceberg TRINO_SCHEMA=tma \
#   ./manifests/trino/apply_trino_airflow_connection.sh
#
# Optional:
#   APPLY_HELM=true   # run infra/helm_upgrade_airflow.sh before restarting pods
#   HELM_TIMEOUT=20m
#   MIGRATIONS_WAIT_TIMEOUT=1200
#   RESTART_PODS=false

set -euo pipefail

NAMESPACE="${NAMESPACE:-airflow}"
SECRET_NAME="${SECRET_NAME:-cafe24-orchestrator-secrets}"
APPLY_HELM="${APPLY_HELM:-false}"
RESTART_PODS="${RESTART_PODS:-true}"

TRINO_HOST="${TRINO_HOST:-121.189.17.250}"
TRINO_PORT="${TRINO_PORT:-30080}"
TRINO_USER="${TRINO_USER:-admin}"
TRINO_CATALOG="${TRINO_CATALOG:-iceberg}"
TRINO_SCHEMA="${TRINO_SCHEMA:-tma}"

AIRFLOW_CONN_TRINO_DEFAULT="trino://${TRINO_USER}@${TRINO_HOST}:${TRINO_PORT}/${TRINO_SCHEMA}?catalog=${TRINO_CATALOG}"
AIRFLOW_CONN_TRINO_DEFAULT_B64="$(printf '%s' "${AIRFLOW_CONN_TRINO_DEFAULT}" | base64 | tr -d '\n')"

if kubectl -n "${NAMESPACE}" get secret "${SECRET_NAME}" >/dev/null 2>&1; then
  kubectl -n "${NAMESPACE}" patch secret "${SECRET_NAME}" --type='merge' \
    -p "{\"data\":{\"airflow_conn_trino_default\":\"${AIRFLOW_CONN_TRINO_DEFAULT_B64}\"}}"
else
  kubectl -n "${NAMESPACE}" create secret generic "${SECRET_NAME}" \
    --from-literal="airflow_conn_trino_default=${AIRFLOW_CONN_TRINO_DEFAULT}"
fi

if [ "${APPLY_HELM}" = "true" ]; then
  ./infra/helm_upgrade_airflow.sh
fi

if [ "${RESTART_PODS}" = "true" ]; then
  for deployment in \
    airflow-scheduler \
    airflow-triggerer \
    airflow-dag-processor \
    airflow-api-server \
    airflow-webserver \
    airflow-worker
  do
    if kubectl -n "${NAMESPACE}" get "deployment/${deployment}" >/dev/null 2>&1; then
      kubectl -n "${NAMESPACE}" rollout restart "deployment/${deployment}"
    fi
  done
fi

echo "Applied Airflow connection trino_default:"
echo "  host=${TRINO_HOST}"
echo "  port=${TRINO_PORT}"
echo "  user=${TRINO_USER}"
echo "  catalog=${TRINO_CATALOG}"
echo "  schema=${TRINO_SCHEMA}"
