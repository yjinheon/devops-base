#!/usr/bin/env bash
# Celeborn PoC 배포. 공식 Helm repo 가 없어 apache/celeborn 태그에서 chart 를 받아 커밋으로 고정한다.
set -euo pipefail
cd "$(dirname "$0")"

CELEBORN_TAG=v0.7.0
CELEBORN_COMMIT=90d79ff96ed26d3ce9ccac0b0d4f653601d73c23
IMAGE_DIGEST=sha256:c2897868ecb5a815e688dd59c01f1d7c2d5527fafc85189fe34b0c77306b0627
SRC="$(mktemp -d)"
trap 'rm -rf "$SRC"' EXIT

git -c advice.detachedHead=false clone -q --depth 1 --branch "$CELEBORN_TAG" --filter=blob:none --sparse https://github.com/apache/celeborn.git "$SRC"
git -C "$SRC" sparse-checkout set charts/celeborn
test "$(git -C "$SRC" rev-parse HEAD)" = "$CELEBORN_COMMIT" || { echo "chart commit 불일치" >&2; exit 1; }

kubectl apply -f 00-namespace.yaml -f 10-priorityclass.yaml -f 20-pdb.yaml -f 30-podmonitor.yaml
helm upgrade --install celeborn "$SRC/charts/celeborn" --namespace celeborn -f values.yaml "$@"
kubectl -n celeborn rollout status statefulset/celeborn-master --timeout=5m
kubectl -n celeborn rollout status statefulset/celeborn-worker --timeout=5m

# 노드가 받은 이미지가 고정한 index digest 와 같은지 본다.
bad=$(kubectl -n celeborn get pods -o jsonpath='{range .items[*]}{.status.containerStatuses[0].imageID}{"\n"}{end}' | grep -v "$IMAGE_DIGEST" || true)
test -z "$bad" || { echo "image digest 불일치: $bad" >&2; exit 1; }
echo "[OK] celeborn 배포, image $IMAGE_DIGEST"
