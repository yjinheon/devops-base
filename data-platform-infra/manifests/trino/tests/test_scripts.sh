#!/usr/bin/env bash
set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TRINO_DIR="$(cd "${TEST_DIR}/.." && pwd)"
tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

assert_contains() {
  local file="$1"
  local expected="$2"
  grep -F -- "${expected}" "${file}" >/dev/null ||
    fail "${file} does not contain: ${expected}"
}

assert_not_contains() {
  local file="$1"
  local unexpected="$2"
  if grep -F -- "${unexpected}" "${file}" >/dev/null; then
    fail "${file} exposes forbidden text: ${unexpected}"
  fi
}

write_env() {
  local destination="$1"
  local include_secure="$2"

  {
    echo 'TMA_MARIADB_USER=test_maria_user'
    echo 'TMA_MARIADB_PASSWORD=test_maria_password'
    echo 'TMA_MARIADB_HOST=maria.test.local'
    echo 'TMA_MARIADB_PORT=3306'
    echo 'CLICKHOUSE_USER=test_clickhouse_user'
    echo 'CLICKHOUSE_PASSWORD=test_clickhouse_password'
    echo 'CLICKHOUSE_HOST=clickhouse.test.local'
    echo 'CLICKHOUSE_PORT=8123'
    if [[ "${include_secure}" == "1" ]]; then
      echo 'CLICKHOUSE_SECURE=false'
    fi
  } >"${destination}"
}

stub_bin="${tmp_dir}/bin"
mkdir -p "${stub_bin}"

cat >"${stub_bin}/kubectl" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
printf 'kubectl %s\n' "$*" >>"${CALL_LOG}"

if [[ " $* " == *" create namespace "* ]]; then
  printf 'apiVersion: v1\nkind: Namespace\nmetadata:\n  name: test\n'
elif [[ " $* " == *" create secret generic "* ]]; then
  printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: test\n'
elif [[ " $* " == *" apply -f - "* ]]; then
  sed -n '1p' >/dev/null
fi
STUB

cat >"${stub_bin}/helm" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
printf 'helm %s\n' "$*" >>"${CALL_LOG}"
STUB

chmod +x "${stub_bin}/kubectl" "${stub_bin}/helm"

ruby -ryaml -e '
  values = YAML.load_file(ARGV.fetch(0))
  catalog = values.fetch("catalogs").fetch("tma_mariadb")
  expected = "connection-url=jdbc:mariadb://${ENV:TMA_MARIADB_HOST}:${ENV:TMA_MARIADB_PORT}"
  abort "MariaDB JDBC URL must not select a database" unless catalog.lines.map(&:strip).include?(expected)
' "${TRINO_DIR}/values.yaml"

missing_env="${tmp_dir}/missing.env"
write_env "${missing_env}" 0
echo 'TMA_MARIADB_DB=tma_test' >>"${missing_env}"
if PATH="${stub_bin}:${PATH}" ENV_FILE="${missing_env}" \
  "${TRINO_DIR}/sync-secret.sh" >"${tmp_dir}/missing.out" 2>"${tmp_dir}/missing.err"; then
  fail "sync-secret.sh accepted an incomplete .env"
fi
assert_contains "${tmp_dir}/missing.err" \
  'missing required .env key: CLICKHOUSE_SECURE'

duplicate_env="${tmp_dir}/duplicate.env"
write_env "${duplicate_env}" 1
echo 'TMA_MARIADB_DB=tma_test' >>"${duplicate_env}"
echo 'CLICKHOUSE_SECURE=true' >>"${duplicate_env}"
: >"${tmp_dir}/duplicate-kubectl.log"
if PATH="${stub_bin}:${PATH}" CALL_LOG="${tmp_dir}/duplicate-kubectl.log" \
  ENV_FILE="${duplicate_env}" "${TRINO_DIR}/sync-secret.sh" \
  >"${tmp_dir}/duplicate.out" 2>"${tmp_dir}/duplicate.err"; then
  fail "sync-secret.sh accepted a duplicated .env key"
fi
assert_contains "${tmp_dir}/duplicate.err" \
  'duplicate required .env key: CLICKHOUSE_SECURE'
if [[ -s "${tmp_dir}/duplicate-kubectl.log" ]]; then
  fail "sync-secret.sh called kubectl before rejecting a duplicate key"
fi

complete_env="${tmp_dir}/complete.env"
write_env "${complete_env}" 1
: >"${tmp_dir}/kubectl.log"
PATH="${stub_bin}:${PATH}" CALL_LOG="${tmp_dir}/kubectl.log" \
  ENV_FILE="${complete_env}" NAMESPACE=trino-test SECRET_NAME=trino-db-test \
  "${TRINO_DIR}/sync-secret.sh" >"${tmp_dir}/sync.out" 2>"${tmp_dir}/sync.err"

assert_contains "${tmp_dir}/kubectl.log" 'create namespace trino-test'
assert_contains "${tmp_dir}/kubectl.log" 'create secret generic trino-db-test'
assert_contains "${tmp_dir}/kubectl.log" 'apply -f -'
assert_not_contains "${tmp_dir}/kubectl.log" 'test_maria_password'
assert_not_contains "${tmp_dir}/sync.out" 'test_maria_password'
assert_not_contains "${tmp_dir}/sync.err" 'test_maria_password'

: >"${tmp_dir}/helm.log"
PATH="${stub_bin}:${PATH}" CALL_LOG="${tmp_dir}/helm.log" \
  SKIP_DATABASE_SECRET_SYNC=1 SKIP_HOST_ALIASES_PATCH=1 \
  SKIP_ROLLOUT_WAIT=1 VALUES_FILE="${TRINO_DIR}/values.yaml" \
  "${TRINO_DIR}/deploy.sh" >"${tmp_dir}/deploy.out" 2>"${tmp_dir}/deploy.err"

assert_contains "${tmp_dir}/helm.log" 'helm upgrade --install trino trino/trino'
assert_contains "${tmp_dir}/helm.log" "-f ${TRINO_DIR}/values.yaml"

echo 'PASS: Trino deployment script contracts'
