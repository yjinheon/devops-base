"""RSS P6 orch Iceberg 쓰기 검증: 같은 smoke 를 로컬 셔플(k8s) / Celeborn(rss) 두 arm 으로 동시에 돌려 결과를 대조한다. 미커밋 lab 도구.

사용 (repo 루트에서):
    uv run python manifests/spark/lab/submit_p6_rss_iceberg.py --print-only   # 두 arm conf 차이만 출력, apply 없음
    uv run python manifests/spark/lab/submit_p6_rss_iceberg.py                # 제출 → 완료 대기 → [ice] 결과 대조

- conf 는 Airflow 와 같은 orch IcebergSparkSettings.build_spark_conf() 다. arm 차이는 remote_shuffle 하나뿐이다.
- 워크로드는 smoke/smoke_iceberg_write.py write 모드(CREATE·append·overwritePartitions·MERGE·DELETE·스트리밍).
  데이터를 생성하므로 두 arm 의 count·합계·xxhash64 합이 정확히 같아야 한다.
- 테이블 iceberg.tmp.p6_orch_<arm>_<ts>, 끝에 DROP PURGE. 실패하면 남으니 Trino 로 확인 후 소유자가 지운다.
- 로컬 spark-submit 은 사내망 TLS 재서명 때문에 안 된다(submit_humuson_obt.py 설명 참고). 클러스터 안 submitter Job 으로 제출한다.
- 정리: Job ttl 1일, ConfigMap 은 `kubectl -n spark delete cm -l lab-job`.
- 오전 cdp 체인과 quota(112Gi) 를 나눠 쓰므로 체인이 끝난 뒤 돌린다. arm 당 driver 2g + executor 최대 2 × 6Gi.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pendulum

from orchestrator.common.spark.submit import (
    K8S_DRIVER_POD_TEMPLATE,
    K8S_EXECUTOR_POD_TEMPLATE,
    K8S_IMAGE,
    IcebergSparkSettings,
)

REPO = Path(__file__).absolute().parents[3]
SCRIPT = REPO / "manifests" / "spark" / "smoke" / "smoke_iceberg_write.py"
NAMESPACE = "spark"
LAB_LABEL = "lab-job"
ARM_LABEL = "pilot-arm"
MOUNT = "/job"
RUN_AS = "data-engineer"
HDFS = "hdfs://10.147.1.17:8020"
ARMS = ("k8s", "rss")
TERMINAL = {"Succeeded", "Failed"}


def settings(run_name: str, arm: str) -> IcebergSparkSettings:
    return IcebergSparkSettings(
        application_name=run_name,
        hdfs_default_fs=HDFS,
        hive_metastore_uri="thrift://kr-hadoop01:9083",
        iceberg_warehouse="s3://datalake",
        rustfs_endpoint="http://kr-hadoop01:19010",
        rustfs_access_key="from-secret",
        rustfs_secret_key="from-secret",
        run_as_user=RUN_AS,
        executor_cores=2,
        executor_memory="4g",
        driver_memory="2g",
        num_executors=2,
        min_executors=1,
        max_executors=2,
        remote_shuffle=arm == "rss",
    )


def spark_conf(run_name: str, arm: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    s = settings(run_name, arm)
    return {
        **s.build_spark_conf(),
        "spark.driver.memory": s.driver_memory,
        "spark.executor.cores": str(s.executor_cores),
        "spark.executor.memory": s.executor_memory,
        "spark.jars": s.all_jars(),
        "spark.kubernetes.driver.podTemplateFile": f"{MOUNT}/driver-pod-template.yaml",
        "spark.kubernetes.executor.podTemplateFile": f"{MOUNT}/executor-pod-template.yaml",
        f"spark.kubernetes.driver.label.{LAB_LABEL}": run_name,
        f"spark.kubernetes.executor.label.{LAB_LABEL}": run_name,
        f"spark.kubernetes.driver.label.{ARM_LABEL}": arm,
        f"spark.kubernetes.executor.label.{ARM_LABEL}": arm,
        "spark.redaction.regex": "(?i)secret|password|token|access[.-]?key|credential",
        **(extra or {}),
    }


def submit_command(run_name: str, arm: str, app_args: list[str], script: Path = SCRIPT, extra: dict[str, str] | None = None) -> list[str]:
    command = [
        "/opt/spark/bin/spark-submit",
        "--master=k8s://https://kubernetes.default.svc",
        "--deploy-mode=cluster",
        f"--name={run_name}",
    ]
    command += [f"--conf={key}={value}" for key, value in spark_conf(run_name, arm, extra).items()]
    return command + [f"file://{MOUNT}/{script.name}", *app_args]


def configmap_manifest(run_name: str, script: Path = SCRIPT) -> dict:
    files = {
        script.name: script,
        "driver-pod-template.yaml": Path(K8S_DRIVER_POD_TEMPLATE),
        "executor-pod-template.yaml": Path(K8S_EXECUTOR_POD_TEMPLATE),
    }
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": run_name, "namespace": NAMESPACE, "labels": {LAB_LABEL: run_name}},
        "data": {name: path.read_text(encoding="utf-8") for name, path in files.items()},
    }


def job_manifest(run_name: str, arm: str, app_args: list[str], script: Path = SCRIPT, extra: dict[str, str] | None = None,
                 command: list[str] | None = None) -> dict:
    labels = {LAB_LABEL: run_name, ARM_LABEL: arm}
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
                        "command": command or submit_command(run_name, arm, app_args, script, extra),
                    }],
                },
            },
        },
    }


def kubectl(*argv: str) -> str:
    out = subprocess.run(["kubectl", "-n", NAMESPACE, *argv], capture_output=True, text=True, check=False)
    return (out.stdout or out.stderr).strip()


def kubectl_apply(manifest: dict) -> None:
    subprocess.run(["kubectl", "apply", "-f", "-"], input=json.dumps(manifest).encode(), check=True)


def driver(run_name: str) -> tuple[str, str]:
    out = kubectl("get", "pod", "-l", f"{LAB_LABEL}={run_name},spark-role=driver",
                  "-o", "jsonpath={range .items[*]}{.metadata.name} {.status.phase}{end}")
    name, _, phase = out.partition(" ")
    return name, phase


def wait_drivers(runs: dict[str, str], timeout_s: int = 3600) -> dict[str, tuple[str, str]]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        state = {arm: driver(run) for arm, run in runs.items()}
        print(f"[p6] {pendulum.now('Asia/Seoul').format('HH:mm:ss')} " + " ".join(f"{a}={p or '-'}" for a, (_, p) in state.items()), flush=True)
        if all(phase in TERMINAL for _, phase in state.values()):
            return state
        time.sleep(20)
    raise TimeoutError(f"drivers not finished in {timeout_s}s: {runs}")


def ice_lines(driver_pod: str) -> list[str]:
    return [line for line in kubectl("logs", driver_pod).splitlines() if line.startswith("[ice]")]


def after_write(lines: list[str]) -> str:
    found = [line for line in lines if line.startswith("[ice] after write")]
    return re.sub(r" snapshots=\d+$", "", found[0]) if found else ""


def print_conf_diff(ts: str) -> None:
    confs = {arm: spark_conf(f"p6-orch-{arm}-{ts}", arm) for arm in ARMS}
    keys = sorted(k for k in confs["k8s"].keys() | confs["rss"].keys()
                  if confs["k8s"].get(k) != confs["rss"].get(k) and LAB_LABEL not in k and ARM_LABEL not in k
                  and k != "spark.app.name")
    for key in keys:
        print(f"{key}\n    k8s={confs['k8s'].get(key)}\n    rss={confs['rss'].get(key)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--print-only", action="store_true")
    args = parser.parse_args()
    ts = pendulum.now("Asia/Seoul").format("MMDDHHmmss")
    if args.print_only:
        print_conf_diff(ts)
        return 0
    runs = {arm: f"p6-orch-{arm}-{ts}" for arm in ARMS}
    for arm, run in runs.items():
        table = f"iceberg.tmp.p6_orch_{arm}_{ts}"
        print(f"[p6] submit {run} table={table}")
        kubectl_apply(configmap_manifest(run))
        kubectl_apply(job_manifest(run, arm, [f"{HDFS}/tmp/spark-smoke/{run}", "write", table, "drop"]))
    state = wait_drivers(runs)
    results = {}
    for arm, (pod, phase) in state.items():
        lines = ice_lines(pod)
        results[arm] = after_write(lines)
        print(f"[p6] {arm} driver={pod} {phase}")
        for line in lines:
            print(f"    {line}")
    same = all(phase == "Succeeded" for _, phase in state.values()) and results["k8s"] and (
        results["k8s"].split("vectorized=", 1)[1] == results["rss"].split("vectorized=", 1)[1]
    )
    print(f"[p6] RESULT {'MATCH' if same else 'DIFF'}")
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
