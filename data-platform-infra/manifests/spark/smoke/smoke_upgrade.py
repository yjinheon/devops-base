"""Spark 패치 버전 전환 스모크: 기존 smoke + 버전·Python·Iceberg·ClickHouse JDBC·event log."""

import os
import sys

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

out = sys.argv[1]
spark = SparkSession.builder.enableHiveSupport().getOrCreate()
sc = spark.sparkContext

print(f"[smoke] spark={spark.version} driver_python={sys.version.split()[0]}")
executor_python = sc.parallelize([0], 1).map(lambda _: __import__("sys").version.split()[0]).collect()
print(f"[smoke] executor_python={executor_python}")
conf = sc.getConf()
print(f"[smoke] eventLog enabled={conf.get('spark.eventLog.enabled', 'false')} dir={conf.get('spark.eventLog.dir', '-')}")

dbs = [r[0] for r in spark.sql("show databases").collect()]
print(f"[smoke] hms databases={len(dbs)} has_gold={'gold' in dbs}")

df = spark.range(0, 50_000_000, numPartitions=40).withColumn("k", F.col("id") % 1000)
agg = df.groupBy("k").agg(F.count("*").alias("n"), F.sum("id").alias("s"))
agg.write.mode("overwrite").parquet(out)
back = spark.read.parquet(out)
rows, total = back.count(), back.agg(F.sum("n")).first()[0]
print(f"[smoke] hdfs rows={rows} total={total}")
assert rows == 1000 and total == 50_000_000, (rows, total)

spark.sql("CREATE NAMESPACE IF NOT EXISTS smoke_ice.db")
spark.sql("CREATE TABLE smoke_ice.db.t (k BIGINT, n BIGINT, s BIGINT) USING iceberg")
agg.writeTo("smoke_ice.db.t").append()
ice = spark.table("smoke_ice.db.t").agg(F.count("*"), F.sum("n")).first()
snapshots = spark.sql("SELECT count(*) FROM smoke_ice.db.t.snapshots").first()[0]
print(f"[smoke] iceberg rows={ice[0]} total={ice[1]} snapshots={snapshots}")
assert ice[0] == 1000 and ice[1] == 50_000_000 and snapshots == 1, (ice, snapshots)
spark.sql("DROP TABLE smoke_ice.db.t PURGE")

loader = spark._jvm.java.lang.Thread.currentThread().getContextClassLoader()
driver_class = loader.loadClass("com.clickhouse.jdbc.ClickHouseDriver")
print(f"[smoke] clickhouse jdbc class={driver_class.getName()}")

local_dirs = sc.parallelize([0], 1).map(lambda _: os.environ.get("SPARK_LOCAL_DIRS")).collect()
print(f"[smoke] executor SPARK_LOCAL_DIRS={local_dirs} OK")
print(f"[smoke] ALL OK app_id={sc.applicationId}")
spark.stop()
