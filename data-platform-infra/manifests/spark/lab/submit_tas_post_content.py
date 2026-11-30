"""job_tas_01_post_content_to_gold 를 클러스터 안 submitter Job 으로 제출한다. 미커밋 lab 도구.

사용 (repo 루트에서):
    uv run python manifests/spark/lab/submit_tas_post_content.py --d-from 2026-08-01 --d-to 2026-08-07   # 1주 측정
    uv run python manifests/spark/lab/submit_tas_post_content.py --d-from 2026-08-01 --d-to 2026-10-31   # 3개월
    ... --print-only   # Job manifest 만 출력(DDL·apply 안 함)

동작
- 제출 전에 로컬(clickhouse_connect)에서 gold 테이블·view DDL 을 apply 한다. CREATE IF NOT EXISTS / CREATE OR REPLACE VIEW 라 반복 실행해도 같다.
- 제출 경로(Fortinet 우회, Secret, pod template, conf)는 submit_humuson_obt.py 의 함수를 그대로 쓴다.
  그 모듈의 APPLICATION 전역만 이 잡으로 바꿔 끼운다.
- 재실행 안전: 테이블은 ReplacingMergeTree(source_loaded_at) ORDER BY (register_id, post_id) 이고 view 가 FINAL 로 읽는다.
  같은 창을 다시 넣어도 view 결과는 같다. 창이 겹쳐도 된다.
- 시각 컬럼은 tz 를 명시하지 않는다(서버 tz = Asia/Seoul). DateTime('tz') 는 JDBC 가 TIMESTAMP_WITH_TIMEZONE 으로 보고해 Spark append 가 쓰기 후 schema 조회에서 실패한다.
- 소요시간: 이 스크립트가 제출~종료 wall time 을 출력하고, driver 로그의 post_content_built / written / verified 이벤트가 단계별 초를 남긴다.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import clickhouse_connect
import pendulum
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).absolute().parent))
import submit_humuson_obt as base

REPO = Path(__file__).absolute().parents[3]
APPLICATION = REPO / "spark_jobs" / "jobs" / "job_tas_01_post_content_to_gold.py"
TABLE = "gold.fct_tas_post_content_batch"
VIEW = "gold.fct_tas_post_content"

TABLE_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    post_id String COMMENT '발송 스케줄 ID(grain). EBAD0020.POST_ID.',
    register_id String COMMENT '회원 아이디. EBAD0020.REGISTER_ID.',
    post_channel LowCardinality(String) COMMENT '발송 채널 코드.',
    subject Nullable(String) COMMENT '메시지 제목(SMS, 메일).',
    message_title Nullable(String) COMMENT '메시지 제목(브랜드메시지, 카카오, LMS, MMS).',
    content_path Nullable(String) COMMENT '메일 콘텐츠 html 저장 경로.',
    message Nullable(String) COMMENT 'MBAD0020.MESSAGE. 카카오·알림톡·LMS·MMS 본문.',
    btn_types Nullable(String) COMMENT 'MBAD0020.BTN_TYPES 원본.',
    btn_names Nullable(String) COMMENT 'MBAD0020.BTN_NAMES 원본.',
    start_date DateTime COMMENT '발송일(KST). START_DATE CHAR14 파싱.',
    end_date Nullable(DateTime) COMMENT '종료일(KST). END_DATE CHAR14 파싱.',
    job_status LowCardinality(String) COMMENT '발송 상태.',
    target_cnt Nullable(Int64) COMMENT '타겟 수.',
    pushed_cnt Nullable(Int64) COMMENT '발송 시도 수.',
    fail_cnt Nullable(Int64) COMMENT '발송 실패 수.',
    unique_open Nullable(Int64) COMMENT '유니크 오픈 수(메일).',
    dup_open Nullable(Int64) COMMENT '중복 오픈 수(메일).',
    unique_click Nullable(Int64) COMMENT '유니크 클릭 수(메일).',
    dup_click Nullable(Int64) COMMENT '중복 클릭 수(메일).',
    source_loaded_at DateTime64(6) COMMENT 'bronze 적재 시각. 버전 컬럼.'
) ENGINE = ReplacingMergeTree(source_loaded_at)
ORDER BY (register_id, post_id)
COMMENT 'tason 발송 스케줄 × 본문. EBAD0020·MBAD0020 최신본, JOB_STATUS 40, SUBJECT 있음.'
"""

VIEW_DDL = f"""
CREATE OR REPLACE VIEW {VIEW} AS
SELECT
    t.post_channel AS post_channel,
    t.register_id AS register_id,
    t.post_id AS post_id,
    t.subject AS subject,
    t.message_title AS message_title,
    t.content_path AS content_path,
    if(t.content_path IS NOT NULL, concat('https://mkt.tason.com/dw_html/', t.content_path), NULL) AS mail_content_url,
    t.message AS message,
    if(t.post_channel IN ('A', 'B'), t.btn_types, NULL) AS btn_types,
    if(t.post_channel IN ('A', 'B'), t.btn_names, NULL) AS btn_names,
    t.start_date AS start_date,
    t.end_date AS end_date,
    t.job_status AS job_status,
    t.target_cnt AS target_cnt,
    t.pushed_cnt AS pushed_cnt,
    t.fail_cnt AS fail_cnt,
    t.pushed_cnt - t.fail_cnt AS success_cnt,
    t.unique_open AS unique_open,
    t.dup_open AS dup_open,
    t.unique_click AS unique_click,
    t.dup_click AS dup_click
FROM {TABLE} AS t FINAL
"""


def apply_clickhouse_ddl() -> None:
    client = clickhouse_connect.get_client(
        host=os.environ["CLICKHOUSE_HOST"],
        port=int(os.environ["CLICKHOUSE_PORT"]),
        username=os.environ["CLICKHOUSE_USER"],
        password=os.environ["CLICKHOUSE_PASSWORD"],
    )
    try:
        client.command(TABLE_DDL)
        client.command(VIEW_DDL)
    finally:
        client.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--d-from", type=date.fromisoformat, required=True)
    parser.add_argument("--d-to", type=date.fromisoformat, required=True)
    parser.add_argument("--table", default=TABLE)
    parser.add_argument("--max-executors", type=int, default=2)
    parser.add_argument("--executor-cores", type=int, default=4)
    parser.add_argument("--executor-memory", default="8g")
    parser.add_argument("--executor-overhead", default="4g")
    parser.add_argument("--print-only", action="store_true")
    return parser.parse_args()


def main() -> int:
    load_dotenv(REPO / ".env")
    args = parse_args()
    base.APPLICATION = APPLICATION
    run_name = f"tas-post-content-{pendulum.now('Asia/Seoul').format('MMDDHHmmss')}"
    print(f"[submit] {run_name} window={args.d_from}~{args.d_to} table={args.table}")
    if args.print_only:
        print(base.json.dumps(base.job_manifest(args, run_name), indent=2, ensure_ascii=False))
        return 0
    apply_clickhouse_ddl()
    started = time.monotonic()
    base.kubectl_apply(base.clickhouse_secret_manifest())
    base.kubectl_apply(base.configmap_manifest(run_name))
    base.kubectl_apply(base.job_manifest(args, run_name))
    base.wait_submitter_started(run_name)
    subprocess.run(["kubectl", "-n", base.NAMESPACE, "logs", "-f", f"job/{run_name}"], check=False)
    phase = base.driver_phase(run_name)
    print(f"[submit] driver={phase} wall={time.monotonic() - started:.0f}s")
    print(f"[submit] driver logs: kubectl -n {base.NAMESPACE} logs {phase.split(' ')[0]}")
    return 0 if phase.endswith("Succeeded") else 1


if __name__ == "__main__":
    sys.exit(main())
