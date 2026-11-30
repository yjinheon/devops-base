#!/usr/bin/env bash
# Celeborn client 를 넣은 Spark 이미지를 빌드해 클러스터 레지스트리에 push 한다.
# 노드는 registry.internal:30500/<REPO>:<TAG> 로 받는다. push 는 port-forward 로 같은 레지스트리에 한다.
set -euo pipefail
cd "$(dirname "$0")"

SPARK_VERSION=3.5.9
CELEBORN_VERSION=0.7.0
REPO=spark
TAG="${SPARK_VERSION}-celeborn-${CELEBORN_VERSION}"
PORT="${PORT:-15000}"
# Docker Desktop 은 dockerd 가 VM 안에 있어 Mac 의 port-forward 가 VM localhost 에 안 보인다.
# VM 안 socat 이 VM localhost:VM_PORT → Mac localhost:PORT 로 넘긴다. localhost 라 insecure 설정이 필요 없다.
VM_PORT="${VM_PORT:-15001}"
RELAY=spark-image-push-relay

kubectl -n registry port-forward svc/docker-registry "${PORT}:5000" >/dev/null &
PF=$!
docker run -d --rm --name "$RELAY" --network host alpine/socat:1.8.0.3 \
  "TCP-LISTEN:${VM_PORT},fork,reuseaddr" "TCP:host.docker.internal:${PORT}" >/dev/null
trap 'kill $PF; docker rm -f "$RELAY" >/dev/null' EXIT
sleep 3

docker buildx build --platform linux/amd64 \
  --build-arg "SPARK_IMAGE=apache/spark:${SPARK_VERSION}-scala2.12-java17-python3-ubuntu" \
  -t "localhost:${VM_PORT}/${REPO}:${TAG}" --push .

echo "pushed: registry.internal:30500/${REPO}:${TAG}"
curl -s "http://localhost:${PORT}/v2/${REPO}/tags/list"
