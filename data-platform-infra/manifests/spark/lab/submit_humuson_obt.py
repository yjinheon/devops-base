"""job_humuson_01_obt_feature_store 를 spark ns 의 submitter Job(클러스터 안 spark-submit)으로 제출한다. 미커밋 lab 도구.

사용 (repo 루트에서):
    uv run python manifests/spark/lab/submit_humuson_obt.py                 # 최근 3개월(어제까지) → iceberg.lab_cdp.cdp_obt_compact_3m
    uv run python manifests/spark/lab/submit_humuson_obt.py --d-from 2026-11-05 --d-to 2026-11-05 --table iceberg.lab_cdp.tmp_obt_smoke
    ... --print-only                                                        # Job manifest 만 출력(아무것도 apply 안 함)

왜 클러스터 안에서 제출하나
- 사내망 Fortinet TLS 검사가 Java 클라이언트의 6443 연결을 "Fortinet Untrusted CA" 로 재서명한다(openssl·kubectl 은 원 인증서).
  로컬 spark-submit(fabric8)은 PKIX 실패. 그 CA 를 신뢰하는 건 MITM 허용이라 하지 않는다.
- 그래서 kubectl(Go, 영향 없음)로 ConfigMap(잡 파일 + pod template) + Job 을 만들고, Job pod 이 in-cluster SA 로 제출한다.
  conf 는 Airflow 와 같은 submit.YarnIcebergSparkSettings(runtime="k8s").build_spark_conf() 를 그대로 쓴다.

전제·비밀
- repo 루트 .env 의 CLICKHOUSE_HOST/PORT/USER/PASSWORD. user/password 는 Secret `spark-clickhouse` 로 apply(stdin) 하고
  driver 에는 secretKeyRef 로만 넣는다. JDBC 옵션으로 executor 까지 전달된다.
- S3 키는 DAG 와 같은 경로: rustfs-secrets → AWS_* secretKeyRef (submit.s3_keys_as_secret_refs).
- CH 동시 쿼리 상한은 job 의 CH_PARALLEL_QUERIES(3) × 2(메시지·행동 read). executor 수와 무관.
- spark-executor quota 128Gi 를 다른 잡과 나눠 쓴다. 기본 executor 2 × (8g + 4g overhead) = 24Gi.
- 정리: Job 은 ttl 1일 후 자동 삭제, ConfigMap 은 `kubectl -n spark delete cm -l lab-job`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pendulum
from dotenv import load_dotenv

from orchestrator.common.spark.submit import (
    K8S_DRIVER_POD_TEMPLATE,
    K8S_EXECUTOR_POD_TEMPLATE,
    K8S_IMAGE,
    YarnIcebergSparkSettings,
    shared_module_paths,
)

REPO = Path(__file__).absolute().parents[3]
APPLICATION = REPO / "spark_jobs" / "jobs" / "job_humuson_01_obt_feature_store.py"
NAMESPACE = "spark"
CH_SECRET = "spark-clickhouse"
CH_JAR = "hdfs:///app/lib/clickhouse-jdbc-0.3.2-patch11-shaded.jar"
LAB_LABEL = "lab-job"
MOUNT = "/job"
RUN_AS = "data-engineer"


def default_window() -> tuple[date, date]:
    """어제(KST)까지 3개월. 3개월 전 같은 날 다음 날부터."""
    d_to = pendulum.now("Asia/Seoul").date().subtract(days=1)
    d_from = d_to.subtract(months=3).add(days=1)
    return date(d_from.year, d_from.month, d_from.day), date(d_to.year, d_to.month, d_to.day)


def shared_modules() -> list[Path]:
    return [Path(path) for path in shared_module_paths(str(APPLICATION)).split(",") if path]


def job_files() -> dict[str, Path]:
    """ConfigMap 키 = /job 아래 파일명."""
    return {
        APPLICATION.name: APPLICATION,
        **{path.name: path for path in shared_modules()},
        "driver-pod-template.yaml": Path(K8S_DRIVER_POD_TEMPLATE),
        "executor-pod-template.yaml": Path(K8S_EXECUTOR_POD_TEMPLATE),
    }


def spark_conf(args: argparse.Namespace, run_name: str) -> dict[str, str]:
    settings = YarnIcebergSparkSettings(
        application_name=run_name,
        hdfs_default_fs="hdfs://10.147.1.17:8020",
        resource_manager_host="10.147.1.17",
        hive_metastore_uri="thrift://kr-hadoop01:9083",
        iceberg_warehouse="s3://datalake",
        rustfs_endpoint="http://kr-hadoop01:19010",
        rustfs_access_key="from-secret",
        rustfs_secret_key="from-secret",
        runtime="k8s",
        run_as_user=RUN_AS,
        extra_jars=CH_JAR,
        executor_cores=args.executor_cores,
        executor_memory=args.executor_memory,
        driver_memory="4g",
        num_executors=args.max_executors,
        min_executors=1,
        max_executors=args.max_executors,
    )
    return {
        **settings.build_spark_conf(),
        "spark.driver.memory": settings.driver_memory,
        "spark.executor.cores": str(settings.executor_cores),
        "spark.executor.memory": settings.executor_memory,
        "spark.executor.memoryOverhead": args.executor_overhead,
        "spark.jars": settings.all_jars(),
        "spark.kubernetes.driver.podTemplateFile": f"{MOUNT}/driver-pod-template.yaml",
        "spark.kubernetes.executor.podTemplateFile": f"{MOUNT}/executor-pod-template.yaml",
        "spark.kubernetes.driverEnv.CH_HOST": os.environ["CLICKHOUSE_HOST"],
        "spark.kubernetes.driverEnv.CH_PORT": os.environ["CLICKHOUSE_PORT"],
        "spark.kubernetes.driver.secretKeyRef.CH_USER": f"{CH_SECRET}:user",
        "spark.kubernetes.driver.secretKeyRef.CH_PASSWORD": f"{CH_SECRET}:password",
        f"spark.kubernetes.driver.label.{LAB_LABEL}": run_name,
        f"spark.kubernetes.executor.label.{LAB_LABEL}": run_name,
        "spark.redaction.regex": "(?i)secret|password|token|access[.]key",
    }


def submit_command(args: argparse.Namespace, run_name: str) -> list[str]:
    command = [
        "/opt/spark/bin/spark-submit",
        "--master=k8s://https://kubernetes.default.svc",
        "--deploy-mode=cluster",
        f"--name={run_name}",
        "--py-files=" + ",".join(f"file://{MOUNT}/{path.name}" for path in shared_modules()),
    ]
    command += [f"--conf={key}={value}" for key, value in spark_conf(args, run_name).items()]
    return command + [
        f"file://{MOUNT}/{APPLICATION.name}",
        "--d-from", args.d_from.isoformat(),
        "--d-to", args.d_to.isoformat(),
        "--table", args.table,
    ]


def configmap_manifest(run_name: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": run_name, "namespace": NAMESPACE, "labels": {LAB_LABEL: run_name}},
        "data": {name: path.read_text(encoding="utf-8") for name, path in job_files().items()},
    }


def job_manifest(args: argparse.Namespace, run_name: str) -> dict:
    labels = {LAB_LABEL: run_name}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": run_name, "namespace": NAMESPACE, "labels": labels},
        "spec": {
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": 86400,
            "template": {
                "metadata": {"labels": {**labels, "spark-role": "submitter"}},
                "spec": {
                    "serviceAccountName": "spark",
                    "restartPolicy": "Never",
                    "priorityClassName": "spark-driver",
                    "hostAliases": [{"ip": "10.147.1.17", "hostnames": ["hadoop-ms01"]}],
                    "nodeSelector": {"workload": "trino"},
                    "tolerations": [{"key": "dedicated", "operator": "Equal", "value": "trino", "effect": "NoSchedule"}],
                    "volumes": [{"name": "job", "configMap": {"name": run_name}}],
                    "containers": [{
                        "name": "submit",
                        "image": K8S_IMAGE,
                        "env": [{"name": "HADOOP_USER_NAME", "value": RUN_AS}],
                        "resources": {"requests": {"memory": "1Gi", "cpu": "200m"}, "limits": {"memory": "1Gi"}},
                        "volumeMounts": [{"name": "job", "mountPath": MOUNT}],
                        "command": submit_command(args, run_name),
                    }],
                },
            },
        },
    }


def clickhouse_secret_manifest() -> dict:
    data = {"user": os.environ["CLICKHOUSE_USER"], "password": os.environ["CLICKHOUSE_PASSWORD"]}
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": CH_SECRET, "namespace": NAMESPACE},
        "type": "Opaque",
        "data": {key: base64.b64encode(value.encode()).decode() for key, value in data.items()},
    }


def kubectl_apply(manifest: dict) -> None:
    """stdin 으로 넘겨 비밀값이 프로세스 인자에 남지 않게 한다. 반복 실행해도 같은 상태."""
    subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(manifest).encode(), check=True)


def kubectl(*argv: str) -> str:
    out = subprocess.run(["kubectl", "-n", NAMESPACE, *argv], capture_output=True, text=True, check=False)
    return (out.stdout or out.stderr).strip()


def wait_submitter_started(run_name: str, timeout_s: int = 600) -> None:
    """logs -f 는 컨테이너가 뜨기 전이면 바로 실패한다."""
    for _ in range(timeout_s // 5):
        phase = kubectl("get", "pod", "-l", f"job-name={run_name}", "-o", "jsonpath={.items[*].status.phase}")
        if phase in {"Running", "Succeeded", "Failed"}:
            return
        time.sleep(5)
    raise TimeoutError(f"submitter pod for {run_name} not started in {timeout_s}s")


def driver_phase(run_name: str) -> str:
    return kubectl("get", "pod", "-l", f"{LAB_LABEL}={run_name},spark-role=driver",
                   "-o", "jsonpath={range .items[*]}{.metadata.name} {.status.phase}{end}")


def parse_args() -> argparse.Namespace:
    d_from, d_to = default_window()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--d-from", type=date.fromisoformat, default=d_from)
    parser.add_argument("--d-to", type=date.fromisoformat, default=d_to)
    parser.add_argument("--table", default="iceberg.lab_cdp.cdp_obt_compact_3m")
    parser.add_argument("--max-executors", type=int, default=2)
    parser.add_argument("--executor-cores", type=int, default=4)
    parser.add_argument("--executor-memory", default="8g")
    parser.add_argument("--executor-overhead", default="4g", help="힙 밖 메모리. 2g 에서 exit 137(container OOM) 발생")
    parser.add_argument("--print-only", action="store_true")
    return parser.parse_args()


def main() -> int:
    load_dotenv(REPO / ".env")
    args = parse_args()
    run_name = f"humuson-obt-{pendulum.now('Asia/Seoul').format('MMDDHHmmss')}"
    print(f"[submit] {run_name} window={args.d_from}~{args.d_to} (+7d reactions) table={args.table}")
    if args.print_only:
        print(json.dumps(job_manifest(args, run_name), indent=2, ensure_ascii=False))
        return 0
    kubectl_apply(clickhouse_secret_manifest())
    kubectl_apply(configmap_manifest(run_name))
    kubectl_apply(job_manifest(args, run_name))
    wait_submitter_started(run_name)
    subprocess.run(["kubectl", "-n", NAMESPACE, "logs", "-f", f"job/{run_name}"], check=False)
    phase = driver_phase(run_name)
    print(f"[submit] driver={phase}")
    print(f"[submit] driver logs: kubectl -n {NAMESPACE} logs {phase.split(' ')[0]}")
    return 0 if phase.endswith("Succeeded") else 1


if __name__ == "__main__":
    sys.exit(main())
