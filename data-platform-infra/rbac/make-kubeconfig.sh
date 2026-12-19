#!/usr/bin/env bash
# 사용법: ./make-kubeconfig.sh [출력경로]   (admin kubeconfig 컨텍스트에서 실행)
#   기본값은 de-user. 다른 계정: SA=ma-monitoring NS=monitoring CTX_NS=monitoring ./make-kubeconfig.sh
#   SA: ServiceAccount 이름 / NS: SA와 토큰 Secret이 있는 네임스페이스 / CTX_NS: 컨텍스트를 만들 네임스페이스들 (첫 번째가 current)
set -euo pipefail

SA=${SA:-de-user}
NS=${NS:-airflow}
CTX_NS=${CTX_NS:-airflow trino}
OUT=${1:-${SA}.kubeconfig}

SERVER=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl -n "$NS" get secret "${SA}-token" -o jsonpath='{.data.ca\.crt}')
TOKEN=$(kubectl -n "$NS" get secret "${SA}-token" -o jsonpath='{.data.token}' | base64 -d)
[[ -n "$CA" && -n "$TOKEN" ]] || { echo "token secret not ready: ${NS}/${SA}-token" >&2; exit 1; }

CONTEXTS=""
for ns in $CTX_NS; do
  CONTEXTS+="- name: ${SA}@${ns}
  context: {cluster: k3s, user: ${SA}, namespace: ${ns}}
"
done
FIRST_NS=${CTX_NS%% *}

umask 077
cat > "$OUT" <<KCFG
apiVersion: v1
kind: Config
clusters:
- name: k3s
  cluster:
    server: ${SERVER}
    certificate-authority-data: ${CA}
users:
- name: ${SA}
  user:
    token: ${TOKEN}
contexts:
${CONTEXTS}current-context: ${SA}@${FIRST_NS}
KCFG
echo "wrote $OUT"
