"""cdp DAG 하나를 YARN 대신 k8s 로 제출한다. cdp worker 컨테이너 안에서 실행.

사용: KUBECONFIG=/tmp/spark-k8s-auth/kubeconfig python /tmp/spark-k8s/pilot/submit_cdp.py \
        --dag cdp_overview_user_event_trends --date 20261028 --target cdp.overview_user_event_trends_k8s

DAG 모듈이 만든 env_vars·spark_settings·sql_ini_path 를 그대로 쓰고, 바꾸는 건 셋뿐이다:
  master(k8s) · target 테이블 · YARN 전용 conf 제거(+ 메모리 overhead 명시)
CH 비밀번호는 driverEnv 로 넘어간다(Spark 가 로그·UI 에서 password 키를 가린다). P2 에서는 k8s Secret 으로.
"""

import argparse
import importlib
import os
import subprocess
import sys
from pathlib import Path

sys.path[:0] = ["/opt/airflow/dags", "/opt/airflow/plugins", "/opt/airflow/config"]
HERE = Path(__file__).absolute().parent
K8S_API = os.environ.get("K8S_API", "https://121.189.17.250:6443")
# YARN 에만 의미가 있거나, driver pod 안에서 덮어쓰면 깨지는 것들
DROP_CONF_PREFIXES = (
    "spark.master",
    "spark.submit.deployMode",
    "spark.yarn.",
    "spark.hadoop.yarn.",
    "spark.shuffle.service.",
    "spark.hadoop.conf.dir",
)
DROP_ENV = {"HADOOP_HOME", "HADOOP_CONF_DIR", "SPARK_CONF_DIR"}

p = argparse.ArgumentParser()
p.add_argument("--dag", default="cdp_overview_user_event_trends")
p.add_argument(
    "--date",
    required=True,
    help="YYYYMMDD (Airflow 템플릿: data_interval_end KST - 1일)",
)
p.add_argument("--target", required=True)
p.add_argument("--executor-memory", default="8g")
p.add_argument("--executor-cores", default="4")
p.add_argument("--max-executors", default="3")
p.add_argument("--ch-conn", default="clickhouse_prod")
p.add_argument(
    "--keep-sizing",
    action="store_true",
    help="DAG 의 메모리·executor 설정을 그대로 쓴다",
)
p.add_argument("--dry-run", action="store_true", help="비밀값을 가린 명령만 출력")
args = p.parse_args()

assert args.target.endswith("_k8s"), "파일럿은 scratch 테이블(_k8s)에만 쓴다"
assert os.environ.get("KUBECONFIG"), "KUBECONFIG 필요"


def export_conn(conn_id: str) -> None:
    # Airflow 3 SDK BaseHook 은 태스크 밖에서 메타DB 를 못 본다 → ORM 으로 읽어 env 로 넣는다.
    key = f"AIRFLOW_CONN_{conn_id.upper()}"
    if key in os.environ:
        return
    from airflow.models import Connection
    from airflow.utils.session import create_session

    with create_session() as session:
        os.environ[key] = (
            session.query(Connection).filter_by(conn_id=conn_id).one().get_uri()
        )


export_conn(args.ch_conn)
mod = importlib.import_module(f"cdp.{args.dag}")
task = next(v for v in vars(mod).values() if hasattr(v, "application_args"))
env = {k: v for k, v in mod.env_vars.items() if k not in DROP_ENV} | {
    "CDP_TARGET_TABLE": args.target
}
conf = {
    k: v
    for k, v in mod.spark_settings.to_spark_conf_dict().items()
    if not k.startswith(DROP_CONF_PREFIXES)
}
if not args.keep_sizing:
    conf |= {
        "spark.executor.memory": args.executor_memory,
        "spark.executor.memoryOverhead": "1g",
        "spark.executor.cores": args.executor_cores,
        "spark.driver.memory": "4g",
        "spark.driver.memoryOverhead": "1g",
        "spark.dynamicAllocation.minExecutors": "1",
        "spark.dynamicAllocation.initialExecutors": "1",
        "spark.dynamicAllocation.maxExecutors": args.max_executors,
    }
conf |= {
    "spark.kubernetes.driver.podTemplateFile": str(HERE.parent / "pod-template.yaml"),
    "spark.kubernetes.executor.podTemplateFile": str(HERE.parent / "pod-template.yaml"),
    "spark.kubernetes.driver.label.spark-pilot": "true",
    "spark.kubernetes.executor.label.spark-pilot": "true",
    "spark.kubernetes.driver.label.task-id": task.task_id,
}
huser = os.environ.get("HADOOP_USER_NAME", "default")
conf |= {f"spark.kubernetes.driverEnv.{k}": v for k, v in env.items()}
conf |= {
    "spark.kubernetes.driverEnv.HADOOP_USER_NAME": huser,
    "spark.executorEnv.HADOOP_USER_NAME": huser,
}

cmd = [
    mod.spark_settings.binary,
    "--master",
    f"k8s://{K8S_API}",
    "--deploy-mode",
    "cluster",
    "--name",
    f"pilot-{task.task_id.replace('_', '-')}"[:50],
    "--properties-file",
    str(HERE.parent / "spark-defaults.conf"),
    "--files",
    mod.sql_ini_path,
]
for k, v in conf.items():
    cmd += ["--conf", f"{k}={v}"]
cmd += [
    task.application,
    *[a for a in task.application_args if not a.startswith("{{")],
    args.date,
]

if args.dry_run:
    print(" \\\n  ".join("--conf …PASSWORD=***" if "PASSWORD" in c else c for c in cmd))
    sys.exit(0)
sys.exit(subprocess.call(cmd, env=os.environ | {"HADOOP_USER_NAME": huser}))
