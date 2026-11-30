"""k8s Spark 플랫폼 스모크: HMS 조회, HDFS 쓰기·읽기, hostPath 셔플."""

import sys

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

out = sys.argv[1]
spark = SparkSession.builder.enableHiveSupport().getOrCreate()

dbs = [r[0] for r in spark.sql("show databases").collect()]
print(f"[smoke] hms databases={len(dbs)} has_gold={'gold' in dbs}")

df = spark.range(0, 50_000_000, numPartitions=40).withColumn("k", F.col("id") % 1000)
agg = df.groupBy("k").agg(F.count("*").alias("n"), F.sum("id").alias("s"))
agg.write.mode("overwrite").parquet(out)
back = spark.read.parquet(out)
rows, total = back.count(), back.agg(F.sum("n")).first()[0]
print(f"[smoke] hdfs rows={rows} total={total}")
assert rows == 1000 and total == 50_000_000, (rows, total)
local_dirs = (
    spark.sparkContext.parallelize([0], 1)
    .map(lambda _: __import__("os").environ.get("SPARK_LOCAL_DIRS"))
    .collect()
)
print(f"[smoke] executor SPARK_LOCAL_DIRS={local_dirs} OK")
spark.stop()
