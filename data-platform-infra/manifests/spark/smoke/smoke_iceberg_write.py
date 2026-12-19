"""Iceberg 버전 전환 스모크: iceberg.tmp 임시 테이블에 쓰기·읽기 전 경로. 사용: smoke_iceberg_write.py <out> <mode> <table> [drop]

4번째 인자 drop 이면 write 끝에 DROP TABLE PURGE (RSS P6 두 arm 비교용, 결과는 [ice] 로그로 비교).

mode=write  : 생성·append·overwritePartitions·MERGE·DELETE·스트리밍 append·증분 읽기·vectorized on/off 비교
mode=compat : 다른 Iceberg 버전에서 읽기 + append 10행
mode=verify : 다시 읽고 DROP TABLE PURGE
"""

import sys

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

out, mode, table = sys.argv[1], sys.argv[2], sys.argv[3]
spark = SparkSession.builder.getOrCreate()
iceberg_version = spark._jvm.org.apache.iceberg.IcebergBuild.version()
print(f"[ice] mode={mode} spark={spark.version} iceberg={iceberg_version} table={table}")


def stats(vectorized: bool) -> tuple:
    spark.conf.set("spark.sql.iceberg.vectorization.enabled", str(vectorized).lower())
    df = spark.table(table)
    row = df.agg(F.count("*"), F.sum("id"), F.sum((F.col("v") * 10).cast("bigint")), F.countDistinct("k"), F.sum(F.length("k")), F.sum(F.xxhash64("id", "k", "v", "d").cast("decimal(38,0)"))).first()
    return tuple(row)


def snapshot_count() -> int:
    return spark.sql(f"SELECT count(*) FROM {table}.snapshots").first()[0]


def generate(start: int, rows: int):
    return (
        spark.range(start, start + rows, numPartitions=8)
        .withColumn("k", F.concat(F.lit("key-"), (F.col("id") % 37).cast("string")))
        .withColumn("v", (F.col("id") % 1000) / 10.0)
        .withColumn("d", F.expr("date_add(date'2026-11-01', cast(id % 5 as int))"))
    )


if mode == "write":
    spark.sql(f"CREATE TABLE {table} (id BIGINT, k STRING, v DOUBLE, d DATE) USING iceberg PARTITIONED BY (d)")
    fmt = [r for r in spark.sql(f"SHOW TBLPROPERTIES {table}").collect() if r["key"] == "format-version"]
    print(f"[ice] format-version={fmt[0]['value'] if fmt else 'unset'}")

    generate(0, 2_000_000).writeTo(table).append()
    first = snapshot_count()
    generate(2_000_000, 1_000_000).writeTo(table).append()
    ids = [int(r["snapshot_id"]) for r in spark.sql(f"SELECT snapshot_id FROM {table}.history ORDER BY made_current_at").collect()]
    incremental = (
        spark.read.format("iceberg")
        .option("start-snapshot-id", str(ids[0]))
        .option("end-snapshot-id", str(ids[1]))
        .load(table)
        .count()
    )
    print(f"[ice] appended snapshots={snapshot_count()} incremental_rows={incremental}")
    assert first == 1 and incremental == 1_000_000, (first, incremental)

    generate(0, 3_000_000).where("d = date'2026-11-01'").withColumn("v", F.lit(-1.0)).writeTo(table).overwritePartitions()
    spark.createDataFrame([(1, "merged", 9.5), (5_000_000, "inserted", 1.5)], "id BIGINT, k STRING, v DOUBLE").createOrReplaceTempView("src")
    spark.sql(
        f"MERGE INTO {table} t USING (SELECT id, k, v, date'2026-11-02' AS d FROM src) s ON t.id = s.id "
        "WHEN MATCHED THEN UPDATE SET k = s.k, v = s.v WHEN NOT MATCHED THEN INSERT *"
    )
    spark.sql(f"DELETE FROM {table} WHERE id % 100 = 7")

    staging = f"{out}/stream-src"
    generate(6_000_000, 50_000).write.mode("overwrite").parquet(staging)
    query = (
        spark.readStream.schema("id BIGINT, k STRING, v DOUBLE, d DATE").parquet(staging)
        .writeStream.format("iceberg")
        .option("checkpointLocation", f"{out}/stream-checkpoint")
        .trigger(availableNow=True)
        .toTable(table)
    )
    query.awaitTermination()

    on, off = stats(True), stats(False)
    print(f"[ice] after write vectorized={on} non_vectorized={off} snapshots={snapshot_count()}")
    assert on == off, (on, off)
    expected = 3_000_000 - 3_000_000 // 100 + 1 + 50_000
    assert on[0] == expected, (on[0], expected)
    if len(sys.argv) > 4 and sys.argv[4] == "drop":
        spark.sql(f"DROP TABLE {table} PURGE")
        print("[ice] dropped")

elif mode == "compat":
    before = stats(True)
    spark.createDataFrame([(9_000_000 + i, "compat", 0.5, None) for i in range(10)], "id BIGINT, k STRING, v DOUBLE, d DATE").writeTo(table).append()
    after = stats(True)
    print(f"[ice] compat before={before} after={after}")
    assert after[0] == before[0] + 10, (before, after)

elif mode == "verify":
    on, off = stats(True), stats(False)
    print(f"[ice] verify vectorized={on} non_vectorized={off} snapshots={snapshot_count()}")
    assert on == off, (on, off)
    spark.sql(f"DROP TABLE {table} PURGE")
    print("[ice] dropped")

print(f"[ice] ALL OK mode={mode} app_id={spark.sparkContext.applicationId}")
spark.stop()
