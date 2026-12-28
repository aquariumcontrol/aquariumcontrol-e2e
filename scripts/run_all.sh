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
