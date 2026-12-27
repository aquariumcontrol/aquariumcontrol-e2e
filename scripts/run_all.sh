#!/usr/bin/env bash
# Runs both Phase 1 (KMP <-> PHP API <-> MariaDB) and Phase 2 (Full Closed Loop
# with aquarium_control + aquarium_test_server + POSIX MQ) and preserves both
# JUnit XML result files in build/test-results/ for scripts/record_test_results.py.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
RESULTS_DIR="${E2E_ROOT}/build/test-results"

rm -rf "${RESULTS_DIR}"
mkdir -p "${RESULTS_DIR}"

echo "=================================================================="
echo "  AquariumControl Cross-Repository E2E: Phase 1 (Client <-> DB)"
echo "=================================================================="
"${SCRIPT_DIR}/run_phase1.sh"

echo ""
echo "=================================================================="
echo "  AquariumControl Cross-Repository E2E: Phase 2 (Full Closed Loop)"
echo "=================================================================="
"${SCRIPT_DIR}/run_phase2.sh"

echo ""
echo "==> Combined Phase 1 + Phase 2 JUnit XML reports in ${RESULTS_DIR}:"
ls -la "${RESULTS_DIR}"
