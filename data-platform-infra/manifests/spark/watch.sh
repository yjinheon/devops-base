#!/usr/bin/env bash
# 사용: manifests/spark/watch.sh [label selector=spark-pilot=true] [간격초=30]  — 가장 최근 driver 가 끝나면 종료
# 예: manifests/spark/watch.sh cdp-task=spark_interest_category_tag 60   |  한 번만: ONCE=1 manifests/spark/watch.sh
set -uo pipefail
SEL=${1:-spark-pilot=true}
INTERVAL=${2:-30}
KUBE_CONTEXT=${KUBE_CONTEXT:-default}
PROM=/api/v1/namespaces/monitoring/services/cdh-prometheus-kube-promet-prometheus:9090/proxy/api/v1/query
k() { kubectl --context "$KUBE_CONTEXT" "$@"; }

prom() {
  k get --raw "$PROM?query=$(python3 -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$1")" 2>/dev/null
}

node_mem() {
  local avail yarn
  avail=$(prom 'node_memory_MemAvailable_bytes{job="cdh-node-exporter"}')
  yarn=$(prom 'yarn_node_used_mb')
  python3 - "$avail" "$yarn" <<'PY'
import json, sys
node = lambda s: "0" + str(int(s.split(":")[0].rsplit(".", 1)[1]) - 124) if s[0].isdigit() else s.replace("kr-hadoop", "")
avail = {node(r["metric"]["instance"]): float(r["value"][1]) / 2**30 for r in json.loads(sys.argv[1] or '{"data":{"result":[]}}')["data"]["result"]}
yarn = {node(r["metric"]["node"]): float(r["value"][1]) / 1024 for r in json.loads(sys.argv[2] or '{"data":{"result":[]}}')["data"]["result"]}
print("  node   avail   yarn")
for n in sorted(avail):
    flag = "  <-- 10G 미만" if avail[n] < 10 else ""
    print(f"  {n}    {avail[n]:5.1f}G  {yarn.get(n, 0):5.1f}G{flag}")
print(f"  yarn 합계 {sum(yarn.values()):.0f}G")
PY
}

while true; do
  clear
  DRIVER=$(k -n spark get pods -l "$SEL,spark-role=driver" --sort-by=.metadata.creationTimestamp -o name 2>/dev/null | tail -1)
  echo "$(date '+%F %T')  selector=$SEL  driver=${DRIVER#pod/}"
  [ -z "$DRIVER" ] && { echo "driver 없음"; sleep "$INTERVAL"; continue; }
  APP=$(k -n spark get "$DRIVER" -o jsonpath='{.metadata.labels.spark-app-selector}')
  PHASE=$(k -n spark get "$DRIVER" -o jsonpath='{.status.phase}')
  START=$(k -n spark get "$DRIVER" -o jsonpath='{.status.startTime}')

  echo; echo "== pods (app $APP, driver $PHASE, 시작 $START)"
  k -n spark get pods -l "spark-app-selector=$APP" -o wide --no-headers \
    | awk '{ if ($1 ~ /driver$/) r = "driver"; else { match($1, /exec-[0-9]+$/); r = substr($1, RSTART, RLENGTH) }
             printf "  %-12s %-10s restarts=%-3s %-6s %s\n", r, $3, $4, $5, $7 }'
  echo "  노드별 executor: $(k -n spark get pods -l "spark-app-selector=$APP,spark-role=executor" --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort | uniq -c | awk '{printf "%s×%s ", $2, $1}')"

  echo; echo "== quota"
  k -n spark get resourcequota --no-headers | sed 's/^/  /'

  echo; echo "== 노드 메모리"
  node_mem

  LOG=$(k -n spark logs "$DRIVER" --tail=3000 2>/dev/null)
  echo; echo "== runner 단계 (최근 5줄)"
  grep '^INFO:__main__' <<<"$LOG" | grep -v PASSWORD | tail -5 | cut -c1-160 | sed 's/^INFO:__main__:/  /'
  echo; echo "== stage 진행 (최근)"
  grep -oE 'Finished task [0-9.]+ in stage [0-9.]+ .*\([0-9]+/[0-9]+\)' <<<"$LOG" | tail -1 | sed -E 's/.*in stage ([0-9.]+).*\(([0-9]+\/[0-9]+)\)/  stage \1: \2 tasks/'
  echo "  quota 거절 누적: $(grep -c 'exceeded quota' <<<"$LOG")   executor 손실: $(grep -cE 'Lost executor|OOMKilled' <<<"$LOG")"
  grep -E 'ERROR|Exception' <<<"$LOG" | grep -vE 'exceeded quota|PASSWORD|PartialGroupNameException' | tail -2 | cut -c1-160 | sed 's/^/  ! /'

  case "$PHASE" in
    Succeeded|Failed)
      echo; echo "driver $PHASE — 종료 $(k -n spark get "$DRIVER" -o jsonpath='{.status.containerStatuses[0].state.terminated.finishedAt}')"
      exit 0 ;;
  esac
  echo; echo "(${INTERVAL}s 후 갱신, Ctrl-C 종료. Spark UI: kubectl -n spark port-forward ${DRIVER} 4040 → http://localhost:4040)"
  [ -n "${ONCE:-}" ] && exit 0; sleep "$INTERVAL"
done
