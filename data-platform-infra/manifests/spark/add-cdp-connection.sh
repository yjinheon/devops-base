#!/usr/bin/env bash
# 사용(cdp 호스트): manifests/spark/add-cdp-connection.sh  — cdp Airflow 에 spark_k8s connection 생성. 이미 있으면 REPLACE=1 로 재생성
set -euo pipefail
CONN_ID=${CONN_ID:-spark_k8s}
MASTER=${MASTER:-k8s://https://121.189.17.250:6443}
C=${C:-$(docker ps --format '{{.Names}}' | grep -m1 worker)}
[ -n "$C" ] || { echo "worker 컨테이너 없음"; exit 1; }

if docker exec "$C" airflow connections get "$CONN_ID" >/dev/null 2>&1; then
  [ -n "${REPLACE:-}" ] || { echo "$CONN_ID 이미 있음 (재생성: REPLACE=1)"; docker exec "$C" airflow connections get "$CONN_ID" -o json; exit 0; }
  docker exec "$C" airflow connections delete "$CONN_ID"
fi

# URI 로 넣으면 k8s://https:// 가 깨진다 → host 로 넣는다. port 는 비운다(host 뒤에 :port 가 붙음)
docker exec "$C" airflow connections add "$CONN_ID" \
  --conn-type spark \
  --conn-host "$MASTER" \
  --conn-extra '{"deploy-mode":"cluster","namespace":"spark"}'

docker exec "$C" airflow connections get "$CONN_ID" -o json
