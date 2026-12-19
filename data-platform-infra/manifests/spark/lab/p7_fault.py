"""RSS P7 장애 주입 하네스. 미커밋 lab 도구.

사용 (repo 루트에서):
    uv run python manifests/spark/lab/p7_fault.py F1        # 시나리오 하나
    uv run python manifests/spark/lab/p7_fault.py F1 F2 F3  # 차례로

시나리오 (arm 은 동시에 제출, 주입은 각 arm 의 자기 pod 에만):
- F1 between  : job0(map+reduce) 끝난 뒤 executor 1개 kubectl delete --grace-period=0 --force       (k8s=E1, rss=F1)
- F2 between  : 같은 시점에 executor 컨테이너 cgroup OOMKill. JVM oom_score_adj=1000 후 메모리 할당   (k8s=E2, rss=F2)
- F3 slowmap  : map stage 도중(MAP_START+25s) executor 1개 강제 삭제
- F4 between  : rss, replicate=false. job0 뒤 Celeborn worker 1개 JVM kill -9 (graceful shutdown off → 재시작 시 데이터 잃음)
- F5 between  : rss, replicate=true. 같은 주입
- F6 slowmap  : rss. map 도중 master leader pod 삭제
- F9 between  : rss. worker sts 0 으로 내린 상태에서 제출 → fallback NEVER 라 즉시 실패해야 한다. 끝나면 4 로 복구
F10 은 rss arm 마다 끝난 뒤 worker 디스크에 app 디렉토리가 남았는지 본다(즉시·heartbeat timeout 300s 뒤는 따로).

지표는 k8s History Server(3.5) REST. CDH 2.4 HS 는 remote/local·removeReason 이 없다.
map 재계산 = map stage 의 모든 attempt 에서 끝난 task 수 − 32. job1 의 map stage 는 출력이 살아 있으면 skipped.
F7(노드 drain)·F8(디스크 임계치)는 운영 pod·디스크를 건드려 소유자 판단으로 뺐다.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pendulum

from submit_p6_rss_iceberg import (
    HDFS,
    LAB_LABEL,
    NAMESPACE,
    REPO,
    configmap_manifest,
    driver,
    job_manifest,
    kubectl,
    kubectl_apply,
)

JOB = REPO / "manifests" / "spark" / "smoke" / "fault_job.py"
RESULTS = Path.home() / "workspace" / "data-orchestrator" / "00_PROJECT_SPARK_ON_K8S" / "spark_on_k8s_ess" / "measure" / "p7_results.jsonl"
HS = "http://127.0.0.1:18080/api/v1/applications/"
MAPS = 32
PAUSE = 60
SLOWMAP_DELAY = 25
CELEBORN = "celeborn"
WORKERS = 4
EXEC_CONTAINER = "spark-kubernetes-executor"
OOM_SCRIPT = (
    "import os\n"
    "pid = next(p for p in os.listdir('/proc') if p.isdigit() and open(f'/proc/{p}/comm').read().strip() == 'java')\n"
    "open(f'/proc/{pid}/oom_score_adj','w').write('1000')\n"
    "print('jvm', pid, 'oom_score_adj=1000', flush=True)\n"
    "import time\n"
    "for _ in range(16):\n"
    "    if os.fork() == 0:\n"
    "        hog = b'x' * (512 << 20)\n"
    "        time.sleep(600)\n"
    "        os._exit(0)\n"
    "    time.sleep(1)\n"
    "time.sleep(120)\n"
)
# memcg OOM 은 rss + adj*limit/1000 로 고른다. hog 하나가 크면 adj 1000 인 JVM 대신 hog 가 죽는다.
# 512MB 씩 나눠 어느 hog 도 JVM 점수를 넘지 않게 한다.

SCENARIOS = {
    "F1": {"mode": "between", "arms": ("k8s", "rss"), "inject": "delete_executor"},
    "F2": {"mode": "between", "arms": ("k8s", "rss"), "inject": "oom_executor"},
    "F3": {"mode": "slowmap", "arms": ("k8s", "rss"), "inject": "delete_executor"},
    "F4": {"mode": "between", "arms": ("rss",), "inject": "kill_worker",
           "extra": {"spark.celeborn.client.push.replicate.enabled": "false"}},
    "F5": {"mode": "between", "arms": ("rss",), "inject": "kill_worker"},
    "F6": {"mode": "slowmap", "arms": ("rss",), "inject": "delete_master_leader"},
    "F9": {"mode": "between", "arms": ("rss",), "inject": None, "pause": 5},
}


def log(msg: str) -> None:
    print(f"[p7] {pendulum.now('Asia/Seoul').format('HH:mm:ss')} {msg}", flush=True)


def sh(*argv: str, check: bool = True) -> str:
    out = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    if check and out.returncode != 0:
        raise RuntimeError(f"{argv}: {out.stderr.strip()}")
    return (out.stdout + out.stderr).strip()


def driver_log(run: str) -> str:
    name, _ = driver(run)
    return kubectl("logs", name) if name else ""


def wait_for(run: str, pattern: str, timeout_s: int = 900) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        name, phase = driver(run)
        text = kubectl("logs", name) if name else ""
        found = re.search(pattern, text)
        if found:
            return found.group(0)
        if phase in {"Succeeded", "Failed"}:
            raise RuntimeError(f"{run} driver {phase} before {pattern!r}")
        time.sleep(3)
    raise TimeoutError(f"{run}: {pattern!r} not seen in {timeout_s}s")


def wait_driver_done(run: str, timeout_s: int = 1800) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        _, phase = driver(run)
        if phase in {"Succeeded", "Failed"}:
            return phase
        time.sleep(5)
    raise TimeoutError(f"{run} driver not finished")


def executor_pods(run: str) -> list[str]:
    out = kubectl("get", "pod", "-l", f"{LAB_LABEL}={run},spark-role=executor",
                  "--field-selector=status.phase=Running", "-o", "jsonpath={.items[*].metadata.name}")
    return sorted(out.split())


def delete_executor(run: str) -> str:
    pod = executor_pods(run)[0]
    kubectl("delete", "pod", pod, "--grace-period=0", "--force")
    return f"deleted {pod}"


def oom_executor(run: str) -> str:
    pod = executor_pods(run)[0]
    out = subprocess.run(["kubectl", "-n", NAMESPACE, "exec", pod, "-c", EXEC_CONTAINER, "--", "python3", "-c", OOM_SCRIPT],
                         capture_output=True, text=True, timeout=180, check=False)
    return f"oom {pod} rc={out.returncode} {(out.stdout + out.stderr).strip()[:160]}"


def celeborn_http(path: str) -> dict:
    for i in range(3):
        out = sh("kubectl", "-n", CELEBORN, "exec", f"celeborn-master-{i}", "-c", "celeborn", "--",
                 "sh", "-c", f"curl -s http://$(hostname -i):9098{path}", check=False)
        try:
            return json.loads(out)
        except ValueError:
            continue
    raise RuntimeError(f"no celeborn master answered {path}")


def kill_worker(run: str) -> str:
    pid_cmd = ('for p in /proc/[0-9]*; do [ "$(head -c 26 $p/cmdline 2>/dev/null)" = /opt/java/openjdk/bin/java ] '
               '&& echo ${p#/proc/}; done')
    pid = sh("kubectl", "-n", CELEBORN, "exec", "celeborn-worker-1", "-c", "celeborn", "--", "sh", "-c", pid_cmd).split()[0]
    sh("kubectl", "-n", CELEBORN, "exec", "celeborn-worker-1", "-c", "celeborn", "--", "kill", "-9", pid, check=False)
    return f"kill -9 celeborn-worker-1 java pid {pid}"


def delete_master_leader(run: str) -> str:
    leader = celeborn_http("/api/v1/masters")["leader"]["id"]
    sh("kubectl", "-n", CELEBORN, "delete", "pod", f"celeborn-master-{leader}")
    return f"deleted leader celeborn-master-{leader}"


INJECTIONS = {f.__name__: f for f in (delete_executor, oom_executor, kill_worker, delete_master_leader)}


def hs(path: str) -> list | dict:
    return json.load(urllib.request.urlopen(HS + path, timeout=60))


def hs_report(app_id: str) -> dict:
    for _ in range(36):
        try:
            if hs(app_id)["attempts"][-1].get("completed"):
                break
        except Exception:
            pass
        time.sleep(5)
    jobs = sorted(hs(f"{app_id}/jobs"), key=lambda j: j["jobId"])
    stages = hs(f"{app_id}/stages")
    map_attempts = [s for s in stages if s["name"].startswith("partitionBy")]
    if not map_attempts:
        raise ValueError("no map stage")
    fetch_failed = 0
    failed_reasons: dict[str, int] = {}
    for s in stages:
        if s.get("numFailedTasks"):
            for t in hs(f"{app_id}/stages/{s['stageId']}/{s['attemptId']}/taskList?status=FAILED&length=1000"):
                reason = (t.get("errorMessage") or "").split("\n")[0].split("(")[0][:60]
                failed_reasons[reason] = failed_reasons.get(reason, 0) + 1
                fetch_failed += reason.startswith("FetchFailed") or "MetadataFetchFailed" in reason
    removed = [e.get("removeReason", "")[:120] for e in hs(f"{app_id}/allexecutors") if e["id"] != "driver" and not e["isActive"]]
    return {
        "jobs": [{k: j.get(k) for k in ("jobId", "status", "numTasks", "numCompletedTasks", "numSkippedTasks",
                                         "numFailedTasks", "numSkippedStages", "numFailedStages")} for j in jobs],
        "map_task_runs": sum(s["numCompleteTasks"] for s in map_attempts),
        "map_recomputed": sum(s["numCompleteTasks"] for s in map_attempts) - MAPS,
        "map_attempts": len([s for s in map_attempts if s["status"] != "SKIPPED"]),
        "map_stages": [(s["stageId"], s["attemptId"], s["status"], s["numCompleteTasks"]) for s in map_attempts],
        "stage_attempts_total": len(stages),
        "fetch_failed": fetch_failed,
        "failed_reasons": failed_reasons,
        "removed_executors": removed,
        "shuffle_remote": sum(s.get("shuffleRemoteBytesRead", 0) for s in stages),
        "shuffle_local": sum(s.get("shuffleLocalBytesRead", 0) for s in stages),
        "duration_s": round(hs(app_id)["attempts"][-1]["duration"] / 1000),
    }


def worker_app_dirs(app_id: str) -> dict[str, int]:
    cmd = f"find /mnt/disk1 -maxdepth 4 -name '*{app_id}*' 2>/dev/null | wc -l"
    return {f"w{i}": int(sh("kubectl", "-n", CELEBORN, "exec", f"celeborn-worker-{i}", "-c", "celeborn", "--",
                            "sh", "-c", cmd, check=False) or 0) for i in range(WORKERS)}


def run_arm(scn: str, spec: dict, arm: str, ts: str) -> dict:
    run = f"p7-{scn.lower()}-{arm}-{ts}"
    pause = spec.get("pause", PAUSE)
    kubectl_apply(configmap_manifest(run, JOB))
    kubectl_apply(job_manifest(run, arm, [spec["mode"], str(pause)], JOB, spec.get("extra")))
    log(f"{run} submitted")
    result: dict = {"scenario": scn, "arm": arm, "run": run, "mode": spec["mode"], "extra": spec.get("extra", {})}
    try:
        app_id = wait_for(run, r"app_id=\S+").split("=", 1)[1]
        result["app_id"] = app_id
        if spec["inject"]:
            if spec["mode"] == "slowmap":
                time.sleep(SLOWMAP_DELAY)
            else:
                wait_for(run, r"\[fault\] READY")
            result["injected"] = INJECTIONS[spec["inject"]](run)
            log(f"{run} {result['injected']}")
    except (RuntimeError, TimeoutError) as err:
        result["inject_error"] = str(err)
    result["driver_phase"] = wait_driver_done(run)
    text = driver_log(run)
    result["fault_lines"] = [l for l in text.splitlines() if l.startswith("[fault]")]
    result["oomkilled_seen"] = "OOMKilled" in text
    result["driver_errors"] = sorted({m[:140] for m in re.findall(r"(?:Exception|Error): [^\n]+", text)})[:6]
    if "app_id" in result:
        try:
            result["hs"] = hs_report(result["app_id"])
        except (ValueError, OSError) as err:
            result["hs_error"] = str(err)
        if arm == "rss" and scn != "F9":
            result["worker_app_dirs_at_end"] = worker_app_dirs(result["app_id"])
    kubectl("delete", "cm", run)
    return result


def scale_workers(replicas: int) -> None:
    sh("kubectl", "-n", CELEBORN, "scale", "sts", "celeborn-worker", f"--replicas={replicas}")
    for _ in range(90):
        ready = sh("kubectl", "-n", CELEBORN, "get", "sts", "celeborn-worker", "-o", "jsonpath={.status.readyReplicas}")
        if int(ready or 0) == replicas and (replicas or not sh("kubectl", "-n", CELEBORN, "get", "pod", "-l",
                                                               "app.kubernetes.io/role=worker", "-o", "name")):
            break
        time.sleep(5)
    log(f"celeborn-worker replicas={replicas} ready")


def wait_celeborn_healthy() -> dict:
    for _ in range(60):
        workers = celeborn_http("/api/v1/workers")
        if len(workers["workers"]) == WORKERS and not workers["excludedWorkers"]:
            break
        time.sleep(5)
    ready = sh("kubectl", "-n", CELEBORN, "get", "pod", "-o",
               "jsonpath={range .items[*]}{.metadata.name}={.status.containerStatuses[0].ready}/{.status.containerStatuses[0].restartCount} {end}")
    return {"workers": len(workers["workers"]), "lost": len(workers["lostWorkers"]),
            "excluded": len(workers["excludedWorkers"]), "pods": ready}


def run_scenario(scn: str) -> list[dict]:
    spec = SCENARIOS[scn]
    ts = pendulum.now("Asia/Seoul").format("MMDDHHmmss")
    before = wait_celeborn_healthy()
    log(f"{scn} start celeborn={before}")
    if scn == "F9":
        scale_workers(0)
    try:
        with ThreadPoolExecutor(len(spec["arms"])) as pool:
            results = list(pool.map(lambda arm: run_arm(scn, spec, arm, ts), spec["arms"]))
    finally:
        if scn == "F9":
            scale_workers(WORKERS)
    after = wait_celeborn_healthy()
    for r in results:
        r["celeborn_before"], r["celeborn_after"] = before, after
        with RESULTS.open("a") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        hsr = r.get("hs", {})
        log(f"{scn} {r['arm']} driver={r['driver_phase']} map_recomputed={hsr.get('map_recomputed')} "
            f"map_attempts={hsr.get('map_attempts')} fetch_failed={hsr.get('fetch_failed')} "
            f"failed={hsr.get('failed_reasons')} dur={hsr.get('duration_s')}s oom={r['oomkilled_seen']}")
        for line in r["fault_lines"]:
            log(f"    {line}")
    log(f"{scn} done celeborn={after}")
    return results


def rereport() -> None:
    lines = [json.loads(l) for l in RESULTS.read_text().splitlines() if l.strip()]
    for r in lines:
        if "app_id" in r:
            r["hs"] = hs_report(r["app_id"])
            log(f"{r['scenario']} {r['arm']} map_recomputed={r['hs']['map_recomputed']} stages={r['hs']['map_stages']}")
    RESULTS.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in lines))


def main() -> int:
    forward = subprocess.Popen(["kubectl", "-n", NAMESPACE, "port-forward", "svc/spark-history", "18080:18080"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(3)
        if sys.argv[1:] == ["--rereport"]:
            rereport()
        for scn in (a for a in sys.argv[1:] if a in SCENARIOS):
            run_scenario(scn)
    finally:
        forward.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
