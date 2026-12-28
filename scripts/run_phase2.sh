#!/usr/bin/env bash

# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Uwe Martin
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

# Phase 2 cross-repository E2E test orchestrator (Full Closed Loop):
#   KMP :shared (JVM + Ktor CIO)
#     <-> PHP REST API (Docker + real aquarium_client over shared /dev/mqueue)
#     <-> MariaDB (aquarium.sql)
#     <-> aquarium_control (simulator mode) <-> aquarium_test_server (TCP 35000)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
WORKSPACE_ROOT="$(cd "${E2E_ROOT}/.." && pwd)"

ANDROID_DIR="${ANDROID_DIR:-${WORKSPACE_ROOT}/aquariumcontrol-android}"
API_DIR="${API_DIR:-${WORKSPACE_ROOT}/aquariumcontrol-api}"
CORE_DIR="${CORE_DIR:-${WORKSPACE_ROOT}/aquariumcontrol-core}"
DATABASE_DIR="${DATABASE_DIR:-${WORKSPACE_ROOT}/aquariumcontrol-database}"
E2E_API_PORT="${E2E_API_PORT:-18081}"
E2E_API_HOST="${E2E_API_HOST:-127.0.0.1}"
KEEP_STACK="${KEEP_STACK:-0}"

COMPOSE_FILE="${E2E_ROOT}/docker-compose.phase2.yml"
COMPOSE_PROJECT="aquariumcontrol_e2e_phase2"
RESULTS_DIR="${E2E_ROOT}/build/test-results"

for req_dir in "${ANDROID_DIR}" "${API_DIR}" "${CORE_DIR}" "${DATABASE_DIR}"; do
  if [[ ! -d "${req_dir}" ]]; then
    echo "ERROR: Required sibling repository not found: ${req_dir}" >&2
    exit 1
  fi
done

cleanup() {
  local exit_code=$?
  if [[ "${exit_code}" != "0" ]]; then
    echo "==> Phase 2 failure diagnostics (core + api logs):" >&2
    E2E_API_PORT="${E2E_API_PORT}" docker compose -p "${COMPOSE_PROJECT}" -f "${COMPOSE_FILE}" logs --tail=60 core api >&2 || true
  fi
  if [[ "${KEEP_STACK}" != "1" ]]; then
    echo "==> Tearing down Phase 2 Docker Compose stack..."
    E2E_API_PORT="${E2E_API_PORT}" docker compose -p "${COMPOSE_PROJECT}" -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
  else
    echo "==> KEEP_STACK=1 set; leaving Phase 2 stack running on http://${E2E_API_HOST}:${E2E_API_PORT}"
  fi
}
trap cleanup EXIT

echo "==> Starting Phase 2 Docker Compose stack (MariaDB + Core/Simulator + PHP API on ${E2E_API_HOST}:${E2E_API_PORT})..."
E2E_API_PORT="${E2E_API_PORT}" docker compose -p "${COMPOSE_PROJECT}" -f "${COMPOSE_FILE}" up -d --build --wait

echo "==> Waiting for API endpoint readiness..."
for attempt in $(seq 1 30); do
  http_code="$(curl -s -o /dev/null -w '%{http_code}' "http://${E2E_API_HOST}:${E2E_API_PORT}/api.php?action=check_auth" || true)"
  if [[ "${http_code}" == "401" || "${http_code}" == "200" ]]; then
    echo "    API ready (HTTP ${http_code} on attempt ${attempt})"
    break
  fi
  if [[ "${attempt}" == "30" ]]; then
    echo "ERROR: API did not become ready on http://${E2E_API_HOST}:${E2E_API_PORT}" >&2
    exit 1
  fi
  sleep 1
done

echo "==> Verifying overlapping thermal window startup abort guard (HAZ__excessive_evaporation)..."
if E2E_API_PORT="${E2E_API_PORT}" docker compose -p "${COMPOSE_PROJECT}" -f "${COMPOSE_FILE}" exec -T core \
    /usr/local/bin/aquarium_control /etc/aquarium_control/aquarium_control_overlap.toml >/tmp/e2e_overlap.out 2>&1; then
  echo "ERROR: aquarium_control unexpectedly succeeded with overlapping heating/ventilation windows!" >&2
  cat /tmp/e2e_overlap.out >&2
  exit 1
else
  echo "    Confirmed: aquarium_control aborted cleanly on overlapping thermal windows."
fi
rm -f /tmp/e2e_overlap.out

echo "==> Running KMP :shared JVM Phase 2 closed-loop E2E suite against http://${E2E_API_HOST}:${E2E_API_PORT}..."
(
  cd "${ANDROID_DIR}"
  ./gradlew :shared:e2ePhase2Test \
    --rerun-tasks \
    "-De2e.host=${E2E_API_HOST}" \
    "-De2e.port=${E2E_API_PORT}" \
    "-De2e.user=admin" \
    "-De2e.password=password123"
)

mkdir -p "${RESULTS_DIR}"
GRADLE_RESULTS="${ANDROID_DIR}/shared/build/test-results/e2ePhase2Test"
if [[ -d "${GRADLE_RESULTS}" ]]; then
  cp "${GRADLE_RESULTS}"/TEST-*.xml "${RESULTS_DIR}/"
  echo "==> Copied Phase 2 JUnit XML results to ${RESULTS_DIR}/"
  ls -la "${RESULTS_DIR}"
else
  echo "WARNING: Expected Gradle JUnit XML directory not found at ${GRADLE_RESULTS}" >&2
fi

echo "==> Phase 2 closed-loop E2E suite PASSED."
