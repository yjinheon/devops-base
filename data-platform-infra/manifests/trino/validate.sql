-- Run from a Trino client (jdbc:trino://121.189.17.250:30080, user=admin).

-- 1) hive catalog provisioned + connector type
SHOW CATALOGS;                                   -- expect: hive present (plus iceberg, system, ...)
SELECT catalog_name, connector_name FROM system.metadata.catalogs;

-- MariaDB and ClickHouse catalogs backed by trino-database-secrets.
SHOW SCHEMAS FROM tma_mariadb;
SHOW SCHEMAS FROM clickhouse;

-- 2) legacy schemas readable through the hive catalog
SHOW SCHEMAS FROM hive;                          -- expect: tma, postman, biz_msg, d0, imc, jira, makeshop_tma, amailcsnew
SHOW TABLES FROM hive.postman;
SELECT count(*) FROM hive.postman.auto100;       -- read works -> backfill via Trino CTAS is viable
SELECT count(*) FROM hive.tma.login_log;

-- 3) iceberg.bronze namespace state (NOTE: already contains tables as of 2026-06-01:
--    cafe24_order_items, cafe24_orders, makeshop_user_dormant_raw,
--    makeshop_user_exit_log_raw, makeshop_user_exit_raw, makeshop_user_raw)
SHOW TABLES FROM iceberg.bronze;                 -- check for collisions with planned ingestion table names
CREATE SCHEMA IF NOT EXISTS iceberg.bronze;

-- 4) backfill rehearsal on one small table (drop after verifying)
-- CREATE TABLE iceberg.bronze.base_code
--   WITH (location = 'hdfs://hadoop-ms01:8020/data/tma/bronze/base_code')
--   AS SELECT * FROM hive.tma.base_code;
-- SELECT (SELECT count(*) FROM hive.tma.base_code) AS legacy_cnt,
--        (SELECT count(*) FROM iceberg.bronze.base_code) AS iceberg_cnt;
-- DROP TABLE iceberg.bronze.base_code;
