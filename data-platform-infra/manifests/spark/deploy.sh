#!/usr/bin/env bash
set -euo pipefail

KUBE_CONTEXT=${KUBE_CONTEXT:-default}
MANIFEST_DIR=$(cd "$(dirname "$0")" && pwd)

kubectl --context "$KUBE_CONTEXT" apply $(printf -- '-f %s ' "$MANIFEST_DIR"/[0-9][0-9]-*.yaml)
kubectl --context "$KUBE_CONTEXT" -n spark get sa,role,rolebinding,resourcequota
kubectl --context "$KUBE_CONTEXT" get priorityclass spark-batch spark-driver
