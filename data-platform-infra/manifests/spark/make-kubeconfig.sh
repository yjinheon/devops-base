#!/usr/bin/env bash
# 사용: manifests/spark/make-kubeconfig.sh <출력 디렉터리>  — spark ns 전용 SA 토큰으로 kubeconfig·token·ca.crt 생성
set -euo pipefail
OUT=${1:?output dir}
KUBE_CONTEXT=${KUBE_CONTEXT:-default}
SERVER=${SERVER:-https://121.189.17.250:6443}
secret() { kubectl --context "$KUBE_CONTEXT" -n spark get secret spark-submit-token -o jsonpath="{.data.$1}"; }
umask 077
mkdir -p "$OUT"
secret token | base64 -d > "$OUT/token"
secret 'ca\.crt' | base64 -d > "$OUT/ca.crt"
cat > "$OUT/kubeconfig" <<YAML
apiVersion: v1
kind: Config
clusters: [{name: k3s, cluster: {server: $SERVER, certificate-authority-data: $(base64 < "$OUT/ca.crt" | tr -d '\n')}}]
users: [{name: spark, user: {token: $(cat "$OUT/token")}}]
contexts: [{name: spark, context: {cluster: k3s, user: spark, namespace: spark}}]
current-context: spark
YAML
echo "wrote $OUT/{kubeconfig,token,ca.crt}"
