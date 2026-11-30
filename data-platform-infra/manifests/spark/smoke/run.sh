#!/usr/bin/env bash
# 클러스터 안 submitter pod 에서 smoke.py 를 k8s cluster mode 로 제출한다.
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="${IMAGE:-apache/spark:3.5.9-scala2.12-java17-python3-ubuntu}"
# 제출 클라이언트 버전을 driver 이미지와 다르게 시험할 때만 바꾼다.
SUBMIT_IMAGE="${SUBMIT_IMAGE:-$IMAGE}"
SCRIPT="${SCRIPT:-smoke.py}"
# 공백으로 구분한 추가 spark conf (key=value).
EXTRA_CONF="${EXTRA_CONF:-}"
# out 경로 뒤에 붙는 스크립트 인자(공백 구분).
SCRIPT_ARGS="${SCRIPT_ARGS:-}"
HDFS="hdfs://10.147.1.17:8020"
HUSER="${HADOOP_USER_NAME:-default}"
RUN="${RUN:-smoke-$(date +%m%d%H%M%S)}"
EXTRA_ARGS=""
ARG_LINES=""
for a in $SCRIPT_ARGS; do ARG_LINES+="            - $a"$'\n'; done
for kv in $EXTRA_CONF; do EXTRA_ARGS+="            - --conf=${kv//\$RUN/$RUN}"$'\n'; done

kubectl -n spark create configmap "$RUN" --from-file="$SCRIPT" --from-file=../pod-template.yaml
kubectl -n spark label configmap "$RUN" spark-smoke=true

kubectl -n spark apply -f - <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: $RUN
  labels: {spark-smoke: "true"}
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 86400
  template:
    metadata:
      labels: {spark-smoke: "true"}
    spec:
      serviceAccountName: spark
      restartPolicy: Never
      priorityClassName: spark-batch
      hostAliases: [{ip: 10.147.1.17, hostnames: [hadoop-ms01]}]
      nodeSelector: {workload: trino}
      tolerations: [{key: dedicated, operator: Equal, value: trino, effect: NoSchedule}]
      volumes: [{name: job, configMap: {name: $RUN}}]
      containers:
        - name: submit
          image: $SUBMIT_IMAGE
          env: [{name: HADOOP_USER_NAME, value: $HUSER}]
          resources: {requests: {memory: 1Gi, cpu: 200m}, limits: {memory: 2Gi}}
          volumeMounts: [{name: job, mountPath: /job}]
          command:
            - /opt/spark/bin/spark-submit
            - --master=k8s://https://kubernetes.default.svc
            - --deploy-mode=cluster
            - --name=$RUN
            - --conf=spark.kubernetes.namespace=spark
            - --conf=spark.kubernetes.container.image=$IMAGE
            - --conf=spark.kubernetes.authenticate.driver.serviceAccountName=spark
            - --conf=spark.kubernetes.driver.podTemplateFile=/job/pod-template.yaml
            - --conf=spark.kubernetes.executor.podTemplateFile=/job/pod-template.yaml
            - --conf=spark.kubernetes.file.upload.path=$HDFS/tmp/spark-upload
            - --conf=spark.kubernetes.driverEnv.HADOOP_USER_NAME=$HUSER
            - --conf=spark.executorEnv.HADOOP_USER_NAME=$HUSER
            - --conf=spark.kubernetes.driver.label.spark-smoke=true
            - --conf=spark.kubernetes.executor.label.spark-smoke=true
            - --conf=spark.kubernetes.executor.volumes.hostPath.spark-local-dir-1.mount.path=/data/spark-local
            - --conf=spark.kubernetes.executor.volumes.hostPath.spark-local-dir-1.options.path=/data/spark-local
            - --conf=spark.kubernetes.executor.volumes.hostPath.spark-local-dir-1.options.type=Directory
            - --conf=spark.hadoop.fs.defaultFS=$HDFS
            - --conf=spark.hadoop.hive.metastore.uris=thrift://kr-hadoop01:9083
            - --conf=spark.sql.catalogImplementation=hive
            - --conf=spark.dynamicAllocation.enabled=true
            - --conf=spark.dynamicAllocation.shuffleTracking.enabled=true
            - --conf=spark.dynamicAllocation.minExecutors=1
            - --conf=spark.dynamicAllocation.maxExecutors=2
            - --conf=spark.driver.memory=2g
            - --conf=spark.executor.memory=4g
            - --conf=spark.executor.cores=2
${EXTRA_ARGS}            - file:///job/$SCRIPT
            - $HDFS/tmp/spark-smoke/$RUN
${ARG_LINES}
EOF
echo "$RUN"
