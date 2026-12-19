"""P7 장애 주입용 잡. 사용: fault_job.py <mode> [pause_s]

같은 partitionBy 셔플을 두 job 이 쓴다.
- job0: map stage(32 task) + reduce. 끝나면 `[fault] READY` 를 찍고 pause_s 초 쉰다 → 하네스가 이 사이에 주입한다.
- job1: map 출력을 재사용하는 reduce 만. map 출력이 살아 있으면 map stage 는 skipped 다.
  job1 에서 map task 가 돌았다면 그게 "map 재계산" 이다.
mode=between : map task 가 바로 끝난다(F1·F2·F4·F5·F10).
mode=slowmap : map task 마다 MAP_SLEEP 초. `[fault] MAP_START` 뒤 하네스가 map 도중에 주입한다(F3·F6).
결과값은 데이터만으로 정해지므로 arm·주입과 무관하게 같아야 한다.
"""

import sys
import time

from pyspark.sql import SparkSession

MAPS = 32
REDUCES = 16
ROWS_PER_MAP = 200_000
MAP_SLEEP = 6
MOD = 1_000_003

mode = sys.argv[1]
pause = int(sys.argv[2]) if len(sys.argv) > 2 else 60
slow = mode == "slowmap"

spark = SparkSession.builder.getOrCreate()
sc = spark.sparkContext


def rows(i):
    if slow:
        time.sleep(MAP_SLEEP)
    base = i * ROWS_PER_MAP
    return ((k % 9973, k) for k in range(base, base + ROWS_PER_MAP))


def mix(it):
    return [sum((k * 31 + v) % MOD for k, v in it)]


shuffled = sc.parallelize(range(MAPS), MAPS).flatMap(rows).partitionBy(REDUCES)
total = MAPS * ROWS_PER_MAP
print(f"[fault] MAP_START mode={mode} app_id={sc.applicationId}", flush=True)
sum0 = shuffled.map(lambda kv: kv[1]).sum()
print(f"[fault] READY job0 sum={sum0} expected={total * (total - 1) // 2}", flush=True)
time.sleep(pause)
sum1 = shuffled.mapPartitions(mix).sum()
print(f"[fault] DONE job1 sum={sum1}", flush=True)
assert sum0 == total * (total - 1) // 2, sum0
spark.stop()
