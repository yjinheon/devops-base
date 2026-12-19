"""RSS P8 성능 비교 하네스. 미커밋 lab 도구.

사용 (repo 루트에서):
    uv run python manifests/spark/lab/p8_bench.py run               # 22:00~00:25 KST 창 안에서 큐를 이어서 돈다
    uv run python manifests/spark/lab/p8_bench.py run --now --only C-fault-0 --tag smoke   # 창 무시, 한 건(검증용)
    uv run python manifests/spark/lab/p8_bench.py metrics           # 끝난 앱 전부 shuffle_metrics.py 로 CSV
    uv run python manifests/spark/lab/p8_bench.py status            # 큐 진행 상황

설계 (plan P8 재범위, 근거는 handoff 261202):
- 잡: orch imc_humuson_user_send 실물. DAG 의 SEND_SETTINGS·CONF_OVERRIDES 를 그대로 쓴다.
  ConfigMap 에 넣는 사본만 고친다: 입력 2개를 TIMESTAMP AS OF AS_OF 로 고정, 대상은 iceberg.tmp.p8_<run>
  (createOrReplace), 끝에 결과 해시를 찍고 DROP PURGE. 사본에 'iceberg.gold.' 이 남으면 제출하지 않는다.
- 구성: A = DA off·executor 5 고정·로컬 셔플 / B = DA + shuffleTracking(현재 운영) / C = DA + Celeborn(replicate on).
  셋 다 executor.instances 5 로 시작(운영 --num-executors 5 와 같음).
- 경로: clean / fault(시작 FAULT_AT 초 뒤 executor 1개 cgroup OOMKill, P7 F2 방식).
- 순서: 회차마다 A,B,C × clean,fault 6건을 번갈아 돈다(시간대 드리프트를 구성에 고르게 나눈다). 3회차 = 18건.
- 한 번에 1건(최대 55Gi). 매 건 전에 시간 창·quota·cdp driver·Celeborn worker 수를 본다.
- 결과 measure/p8_runs.jsonl (키 cfg-path-rep 로 이어 돌기), 지표 measure/p8_metrics.csv.
"""

from __future__ import annotations

import argparse
import json
import re
import runpy
import subprocess
import sys
import time
from pathlib import Path

import pendulum

import p7_fault
from submit_p6_rss_iceberg import (
    HDFS,
    LAB_LABEL,
    MOUNT,
    NAMESPACE,
    REPO,
    driver,
    job_manifest,
    kubectl,
    kubectl_apply,
)
from orchestrator.common.spark.submit import (
    K8S_DRIVER_POD_TEMPLATE,
    K8S_EXECUTOR_POD_TEMPLATE,
    SHARED_JOB_MODULES,
)

ORCH = Path.home() / "workspace" / "data-orchestrator"
DAG = ORCH / "dags" / "imc" / "mart" / "dag_imc_mart_hhid_daily.py"
APPLICATION = ORCH / "spark_jobs" / "jobs" / "job_imc_07_build_humuson_user_send.py"
MEASURE = ORCH / "00_PROJECT_SPARK_ON_K8S" / "spark_on_k8s_ess" / "measure"
RUNS = MEASURE / "p8_runs.jsonl"
AS_OF = "2026-12-02 02:00:00"
FAULT_AT = 420
CONFIGS = ("A", "B", "C")
PATHS = ("clean", "fault")
REPS = 3
WINDOW_START, WINDOW_END = (22, 0), (0, 25)  # cdp 새벽 체인이 00:25 에 시작한다
RUN_BUDGET_MIN = 30
QUOTA_FREE_GI = 60
CDH_HS = "http://10.147.1.125:18088"
OOM_SCRIPT = p7_fault.OOM_SCRIPT.replace("range(16)", "range(28)")
TARGET_LINE = 'TARGET_TABLE = "iceberg.gold.agg_humuson_user_send"'
INPUTS = "spark.table(SILVER_TABLE), spark.table(REGISTRY_TABLE)"
COMMIT_LINE = '    log_event(logger, "aggregate_committed", context, row_count=metrics.row_count)\n'
RESULT_BLOCK = (
    "    stats = spark.sql(\n"
    "        f\"SELECT count(*), sum(send_count), sum(cast(xxhash64(humuson_id, key_value, send_count, \"\n"
    "        f\"first_sent_at, last_sent_at) as decimal(38,0))) FROM {TARGET_TABLE}\"\n"
    "    ).first()\n"
    "    print(f\"[p8] RESULT {tuple(stats)}\", flush=True)\n"
    "    spark.sql(f\"DROP TABLE {TARGET_TABLE} PURGE\")\n"
    "    print(\"[p8] dropped\", flush=True)\n"
)


def log(msg: str) -> None:
    print(f"[p8] {pendulum.now('Asia/Seoul').format('MM-DD HH:mm:ss')} {msg}", flush=True)


def dag_globals() -> dict:
    return runpy.run_path(str(DAG))


def patched_job(table: str) -> str:
    src = APPLICATION.read_text()
    reps = {
        TARGET_LINE: f'TARGET_TABLE = "{table}"',
        INPUTS: (f"spark.sql(f\"SELECT * FROM {{SILVER_TABLE}} TIMESTAMP AS OF '{AS_OF}'\"), "
                 f"spark.sql(f\"SELECT * FROM {{REGISTRY_TABLE}} TIMESTAMP AS OF '{AS_OF}'\")"),
        "    ).overwrite(F.lit(True))": "    ).createOrReplace()",
        COMMIT_LINE: COMMIT_LINE + RESULT_BLOCK,
    }
    for old, new in reps.items():
        if src.count(old) != 1:
            raise RuntimeError(f"job source changed, cannot patch: {old[:60]!r}")
        src = src.replace(old, new)
    if "iceberg.gold." in src or not table.startswith("iceberg.tmp."):
        raise RuntimeError("patched job still targets gold")
    return src


def spark_conf(run: str, cfg: str, g: dict) -> dict[str, str]:
    base = g["SEND_SETTINGS"].model_copy(update={
        "application_name": run,
        "rustfs_access_key": "from-secret",
        "rustfs_secret_key": "from-secret",
        "remote_shuffle": cfg == "C",
    })
    overrides = {**g["CONF_OVERRIDES"], "spark.task.maxFailures": "8", "spark.executor.memoryOverhead": "3g"}
    if cfg == "A":
        overrides["spark.dynamicAllocation.enabled"] = "false"
    return {
        **base.build_spark_conf(overrides),
        "spark.driver.memory": base.driver_memory,
        "spark.executor.cores": str(base.executor_cores),
        "spark.executor.memory": base.executor_memory,
        "spark.executor.instances": str(base.num_executors),
        "spark.jars": base.all_jars(),
        "spark.archives": base.python_archive_resource,
        "spark.kubernetes.driver.podTemplateFile": f"{MOUNT}/driver-pod-template.yaml",
        "spark.kubernetes.executor.podTemplateFile": f"{MOUNT}/executor-pod-template.yaml",
        f"spark.kubernetes.driver.label.{LAB_LABEL}": run,
        f"spark.kubernetes.executor.label.{LAB_LABEL}": run,
        "spark.kubernetes.driver.label.p8-cfg": cfg,
        "spark.kubernetes.executor.label.p8-cfg": cfg,
        "spark.redaction.regex": "(?i)secret|password|token|access[.-]?key|credential",
    }


def configmap(run: str, table: str) -> dict:
    data = {APPLICATION.name: patched_job(table)}
    data.update({name: (ORCH / "spark_jobs" / name).read_text() for name in SHARED_JOB_MODULES})
    data["driver-pod-template.yaml"] = Path(K8S_DRIVER_POD_TEMPLATE).read_text()
    data["executor-pod-template.yaml"] = Path(K8S_EXECUTOR_POD_TEMPLATE).read_text()
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": run, "namespace": NAMESPACE, "labels": {LAB_LABEL: run}}, "data": data}


def command(run: str, cfg: str, g: dict) -> list[str]:
    return [
        "/opt/spark/bin/spark-submit",
        "--master=k8s://https://kubernetes.default.svc",
        "--deploy-mode=cluster",
        f"--name={run}",
        "--py-files=" + ",".join(f"file://{MOUNT}/{name}" for name in SHARED_JOB_MODULES),
        *[f"--conf={k}={v}" for k, v in spark_conf(run, cfg, g).items()],
        f"file://{MOUNT}/{APPLICATION.name}",
        "--batch-id", f"p8:{run}",
    ]


def queue() -> list[tuple[str, str, int]]:
    return [(cfg, path, rep) for rep in range(REPS) for path in PATHS for cfg in CONFIGS]


def done_keys() -> set[str]:
    if not RUNS.exists():
        return set()
    return {r["key"] for r in map(json.loads, RUNS.read_text().splitlines())
            if r.get("tag") == "bench" and not r.get("invalid") and r.get("driver_phase") == "Succeeded" and r.get("result")}


def in_window(now: pendulum.DateTime) -> bool:
    end = now.add(minutes=RUN_BUDGET_MIN)
    start_ok = (now.hour, now.minute) >= WINDOW_START or (now.hour, now.minute) < WINDOW_END
    end_ok = (end.hour, end.minute) >= WINDOW_START or (end.hour, end.minute) < WINDOW_END
    return start_ok and end_ok


def executor_quota_used_gi() -> float:
    used = kubectl("get", "resourcequota", "spark-executor", "-o", "jsonpath={.status.used.requests\\.memory}")
    if used.endswith("Gi"):
        return float(used[:-2])
    if used.endswith("Mi"):
        return float(used[:-2]) / 1024
    return float(used or 0) / 2**30


def cluster_ready() -> str:
    """빈 문자열이면 제출해도 된다. 아니면 이유."""
    cdp = kubectl("get", "pod", "-l", "spark-role=driver,cdp-task", "--field-selector=status.phase=Running", "-o", "name")
    if cdp:
        return f"cdp driver running: {cdp.split()[0]}"
    used = executor_quota_used_gi()
    if used > 112 - QUOTA_FREE_GI:
        return f"executor quota used {used:.0f}Gi"
    workers = p7_fault.celeborn_http("/api/v1/workers")
    if len(workers["workers"]) != p7_fault.WORKERS or workers["excludedWorkers"]:
        return f"celeborn workers {len(workers['workers'])}, excluded {len(workers['excludedWorkers'])}"
    return ""


def oom_one_executor(run: str) -> str:
    pod = p7_fault.executor_pods(run)[0]
    out = subprocess.run(["kubectl", "-n", NAMESPACE, "exec", pod, "-c", p7_fault.EXEC_CONTAINER, "--",
                          "python3", "-c", OOM_SCRIPT], capture_output=True, text=True, timeout=240, check=False)
    return f"oom {pod} rc={out.returncode} {(out.stdout + out.stderr).strip()[:120]}"


def celeborn_usage() -> dict[str, str]:
    out = subprocess.run(["kubectl", "top", "pod", "-n", "celeborn", "--no-headers"],
                         capture_output=True, text=True, check=False).stdout
    return {line.split()[0]: f"{line.split()[1]}/{line.split()[2]}" for line in out.splitlines() if line.strip()}


def wait_app_id(run: str, timeout_s: int = 600) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        out = kubectl("get", "pod", "-l", f"{LAB_LABEL}={run},spark-role=driver",
                      "-o", "jsonpath={.items[0].metadata.labels.spark-app-selector} {.items[0].status.phase}")
        app, _, phase = out.partition(" ")
        if re.fullmatch(r"spark-[0-9a-f]{32}", app) and phase == "Running":
            return app
        time.sleep(5)
    raise TimeoutError(f"{run} driver not running in {timeout_s}s")


def run_one(cfg: str, path: str, rep: int, tag: str, g: dict) -> dict:
    stamp = pendulum.now("Asia/Seoul").format("MMDDHHmmss")
    run = f"p8-{cfg.lower()}-{path}-{rep}-{stamp}"
    table = f"iceberg.tmp.p8_{cfg.lower()}_{path}_{rep}_{stamp}"
    rec: dict = {"key": f"{cfg}-{path}-{rep}", "tag": tag, "cfg": cfg, "path": path, "rep": rep, "run": run,
                 "table": table, "as_of": AS_OF, "submitted_kst": pendulum.now("Asia/Seoul").to_datetime_string(),
                 "quota_used_gi_before": executor_quota_used_gi()}
    kubectl_apply(configmap(run, table))
    kubectl_apply(job_manifest(run, cfg, [], command=command(run, cfg, g)))
    log(f"{run} submitted")
    try:
        rec["app_id"] = wait_app_id(run)
        if path == "fault":
            deadline = time.time() + FAULT_AT
            while time.time() < deadline and driver(run)[1] == "Running":
                time.sleep(10)
            if driver(run)[1] == "Running":
                rec["injected"] = oom_one_executor(run)
                rec["injected_after_s"] = FAULT_AT
                log(f"{run} {rec['injected']}")
            else:
                rec["inject_error"] = "driver finished before FAULT_AT"
        samples = []
        while driver(run)[1] not in {"Succeeded", "Failed"}:
            samples.append(celeborn_usage())
            time.sleep(30)
        rec["celeborn_top_samples"] = samples[-3:]
    except (RuntimeError, TimeoutError) as err:
        rec["error"] = str(err)
    rec["driver_phase"] = p7_fault.wait_driver_done(run, timeout_s=3600)
    text = p7_fault.driver_log(run)
    rec["result"] = next((l.split("RESULT ", 1)[1] for l in text.splitlines() if l.startswith("[p8] RESULT ")), None)
    rec["dropped"] = "[p8] dropped" in text
    rec["oomkilled_seen"] = "OOMKilled" in text
    rec["finished_kst"] = pendulum.now("Asia/Seoul").to_datetime_string()
    kubectl("delete", "cm", run)
    with RUNS.open("a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    log(f"{run} {rec['driver_phase']} result={rec['result']} dropped={rec['dropped']} oom={rec['oomkilled_seen']}")
    return rec


def cmd_run(args: argparse.Namespace) -> int:
    g = dag_globals()
    todo = [q for q in queue() if f"{q[0]}-{q[1]}-{q[2]}" not in done_keys()]
    if args.only:
        cfg, path, rep = args.only.split("-")
        todo = [(cfg, path, int(rep))]
    log(f"queue {len(todo)} left: {[f'{c}-{p}-{r}' for c, p, r in todo]}")
    for cfg, path, rep in todo:
        while True:
            now = pendulum.now("Asia/Seoul")
            if not args.now and not in_window(now):
                log(f"outside window at {now.format('HH:mm')}, stop")
                return 0
            reason = cluster_ready()
            if not reason:
                break
            log(f"wait: {reason}")
            time.sleep(60)
        run_one(cfg, path, rep, args.tag, g)
    log("queue empty")
    return 0


def cmd_metrics(_: argparse.Namespace) -> int:
    recs = [json.loads(l) for l in RUNS.read_text().splitlines()]
    ids = [r["app_id"] for r in recs if r.get("app_id")]
    argv = [sys.executable, str(MEASURE / "shuffle_metrics.py"), "--hs", CDH_HS, "--raw-dir", str(MEASURE / "raw_p8"),
            "--out", str(MEASURE / "p8_metrics.csv")]
    for app in ids:
        argv += ["--app", app]
    return subprocess.run(argv, check=False).returncode


def cmd_status(_: argparse.Namespace) -> int:
    done = done_keys()
    for cfg, path, rep in queue():
        key = f"{cfg}-{path}-{rep}"
        print(f"{key:12s} {'done' if key in done else '-'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--now", action="store_true", help="시간 창 무시")
    run.add_argument("--only", help="예: C-fault-0")
    run.add_argument("--tag", default="bench", help="bench 만 큐 완료로 센다")
    sub.add_parser("metrics")
    sub.add_parser("status")
    args = parser.parse_args()
    return {"run": cmd_run, "metrics": cmd_metrics, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
