"""3.5.9 executor SIGSEGV 재현: imc bronze 증분 읽기 + cache + count. 쓰기 없음."""

import os
import sys

from pyspark.sql import SparkSession

TABLE = "iceberg.imc_bronze.request_log"
SNAPSHOTS = int(sys.argv[2]) if len(sys.argv) > 2 else 6

spark = SparkSession.builder.getOrCreate()
conf = spark.sparkContext.getConf()
print(
    f"[repro] spark={spark.version} "
    f"vectorization={conf.get('spark.sql.iceberg.vectorization.enabled', 'default')} "
    f"arrow_env={conf.get('spark.executorEnv.ARROW_ENABLE_UNSAFE_MEMORY_ACCESS', 'unset')}"
)
ancestors = [
    int(r["snapshot_id"])
    for r in spark.sql(
        f"SELECT snapshot_id FROM {TABLE}.history WHERE is_current_ancestor ORDER BY made_current_at"
    ).collect()
]
start, end = ancestors[-(SNAPSHOTS + 1)], ancestors[-1]
print(f"[repro] ancestors={len(ancestors)} start={start} end={end}")
df = (
    spark.read.format("iceberg")
    .option("start-snapshot-id", str(start))
    .option("end-snapshot-id", str(end))
    .load(TABLE)
)
df.cache()
rows = df.count()
again = df.count()
print(f"[repro] rows={rows} again={again} java={spark._jvm.java.lang.System.getProperty('java.vm.version')}")
executor_java = (
    spark.sparkContext.parallelize([0], 1)
    .map(lambda _: (os.environ.get("ARROW_ENABLE_UNSAFE_MEMORY_ACCESS"), os.environ.get("JAVA_HOME")))
    .collect()
)
print(f"[repro] executor env={executor_java}")
print(f"[repro] ALL OK app_id={spark.sparkContext.applicationId}")
spark.stop()
