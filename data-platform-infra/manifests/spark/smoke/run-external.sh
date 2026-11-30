#!/usr/bin/env bash
# 클러스터 밖 호스트에서 smoke.py 를 제출한다. 사용: KUBECONFIG=<kubeconfig> smoke/run-external.sh
set -euo pipefail
cd "$(dirname "$0")"
: "${KUBECONFIG:?KUBECONFIG 필요}"
HUSER="${HADOOP_USER_NAME:-default}"
RUN="smoke-ext-$(date +%m%d%H%M%S)"
export HADOOP_USER_NAME="$HUSER"
"${SPARK_HOME:-/opt/spark}/bin/spark-submit" \
  --master k8s://"${K8S_API:-https://121.189.17.250:6443}" \
  --deploy-mode cluster \
  --name "$RUN" \
  --properties-file ../spark-defaults.conf \
  --conf spark.kubernetes.driver.podTemplateFile="$PWD/../pod-template.yaml" \
  --conf spark.kubernetes.executor.podTemplateFile="$PWD/../pod-template.yaml" \
  --conf spark.kubernetes.driverEnv.HADOOP_USER_NAME="$HUSER" \
  --conf spark.executorEnv.HADOOP_USER_NAME="$HUSER" \
  --conf spark.kubernetes.driver.label.spark-smoke=true \
  --conf spark.kubernetes.executor.label.spark-smoke=true \
  --conf spark.dynamicAllocation.minExecutors=1 \
  --conf spark.dynamicAllocation.maxExecutors=2 \
  --conf spark.driver.memory=2g \
  --conf spark.executor.memory=4g \
  --conf spark.executor.cores=2 \
  smoke.py hdfs://10.147.1.17:8020/tmp/spark-smoke/"$RUN"
echo "$RUN"
