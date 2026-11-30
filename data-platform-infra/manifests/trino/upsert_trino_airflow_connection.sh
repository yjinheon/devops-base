#!/usr/bin/env bash
# Upsert Airflow metadata DB connection conn_id=trino_default without Helm upgrade.
#
# Usage:
#   TRINO_HOST=121.189.17.250 TRINO_PORT=30080 TRINO_USER=admin \
#   TRINO_CATALOG=iceberg TRINO_SCHEMA=tma \
#   ./manifests/trino/upsert_trino_airflow_connection.sh

set -euo pipefail

NAMESPACE="${NAMESPACE:-airflow}"
AIRFLOW_EXEC_TARGET="${AIRFLOW_EXEC_TARGET:-deploy/airflow-scheduler}"
CONN_ID="${CONN_ID:-trino_default}"

TRINO_HOST="${TRINO_HOST:-121.189.17.250}"
TRINO_PORT="${TRINO_PORT:-30080}"
TRINO_USER="${TRINO_USER:-admin}"
TRINO_CATALOG="${TRINO_CATALOG:-iceberg}"
TRINO_SCHEMA="${TRINO_SCHEMA:-tma}"

CONN_URI="trino://${TRINO_USER}@${TRINO_HOST}:${TRINO_PORT}/${TRINO_SCHEMA}?catalog=${TRINO_CATALOG}"

kubectl -n "${NAMESPACE}" exec "${AIRFLOW_EXEC_TARGET}" -- \
  airflow connections delete "${CONN_ID}" >/dev/null 2>&1 || true

kubectl -n "${NAMESPACE}" exec "${AIRFLOW_EXEC_TARGET}" -- \
  airflow connections add "${CONN_ID}" \
    --conn-uri "${CONN_URI}"

kubectl -n "${NAMESPACE}" exec "${AIRFLOW_EXEC_TARGET}" -- \
  airflow connections get "${CONN_ID}"

echo "Upserted Airflow connection ${CONN_ID} in namespace ${NAMESPACE}."
