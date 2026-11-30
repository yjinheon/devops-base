"""k8s cdp DAG 의 Spark task 를 운영과 같은 경로(SparkSubmitHook)로 scratch 테이블에 한 번 제출한다.
cdp worker 컨테이너 안에서 실행. P6: 같은 날짜를 --rss 켠 것/끈 것 두 번 동시에 돌려 결과를 대조한다.

사용(KST 날짜, DAG 의 data_interval_end - 1일과 같은 값):
  python /tmp/submit_cdp_k8s.py --dag cdp_client_tag_map --date 20261129 --target cdp.client_tag_map_daily_k8s
  python /tmp/submit_cdp_k8s.py --dag cdp_client_tag_map --date 20261129 --target cdp.client_tag_map_daily_rss --rss

DAG 모듈의 task 를 그대로 쓰고 바꾸는 건 넷뿐이다: target 테이블 · remote_shuffle · --date 값 · 라벨/이름(운영 cdp-task 와 섞이지 않게).
submit_cdp.py 는 YARN DAG 용(자체 pod template·properties-file)이라 이미 k8s 인 DAG 에는 이 스크립트를 쓴다.
"""

import argparse
import importlib
import os
import sys

sys.path[:0] = ["/opt/airflow/dags", "/opt/airflow/plugins", "/opt/airflow/config"]

p = argparse.ArgumentParser()
p.add_argument("--dag", required=True, help="dags/cdp 아래 모듈 이름 (예: cdp_client_tag_map)")
p.add_argument("--date", required=True, help="YYYYMMDD")
p.add_argument("--target", required=True)
p.add_argument("--rss", action="store_true", help="remote_shuffle=True (Celeborn)")
p.add_argument("--dry-run", action="store_true", help="비밀값을 가린 명령만 출력")
args = p.parse_args()

assert args.target.endswith(("_k8s", "_rss")), "scratch 테이블(_k8s/_rss)에만 쓴다"
assert len(args.date) == 8 and args.date.isdigit(), "--date 는 YYYYMMDD"


def export_conn(conn_id: str) -> None:
    # Airflow 3 SDK BaseHook 은 태스크 밖에서 메타DB 를 못 본다 → ORM 으로 읽어 env 로 넣는다.
    key = f"AIRFLOW_CONN_{conn_id.upper()}"
    if key in os.environ:
        return
    from airflow.models import Connection
    from airflow.utils.session import create_session

    with create_session() as session:
        os.environ[key] = session.query(Connection).filter_by(conn_id=conn_id).one().get_uri()


export_conn("clickhouse_prod")  # DAG 모듈 import 때 env_vars 를 만든다
mod = importlib.import_module(f"cdp.{args.dag}")
task = next(v for v in vars(mod).values() if hasattr(v, "application_args"))
settings = mod.spark_settings.model_copy(update={"remote_shuffle": args.rss})
assert settings.is_k8s, f"{args.dag} 는 k8s DAG 가 아니다 → submit_cdp.py"
assert args.target != mod.env_vars["CDP_TARGET_TABLE"], "운영 테이블"
export_conn(task._conn_id)

arm = "rss" if args.rss else "k8s"
task.conf = settings.to_spark_conf_dict() | {
    f"spark.kubernetes.{role}.label.{k}": v
    for role in ("driver", "executor")
    for k, v in (("spark-pilot", "true"), ("pilot-arm", arm), ("task-id", task.task_id))
}
task.env_vars = mod.env_vars | {"CDP_TARGET_TABLE": args.target}
task.application_args = [args.date if a.startswith("{{") else a for a in task.application_args]
task.name = f"pilot-{arm}-{task.task_id.removeprefix('spark_').replace('_', '-')}"[:50]

hook = task._get_hook()
if args.dry_run:
    print(hook._mask_cmd(hook._build_spark_submit_command(task.application)))
    sys.exit(0)
hook.submit(task.application)
