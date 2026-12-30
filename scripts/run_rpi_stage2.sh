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

# Stage 2 Virtual Raspberry Pi 4B Closed-Loop Hardware-Mocked E2E Runner (macOS & Linux).
#
# Prerequisites (not committed to git):
#   1. Raspberry Pi OS Trixie ARM64 image in aquariumcontrol-e2e/images/ (*.img or *.img.xz)
#   2. AquariumControl ARM64 Debian package in aquariumcontrol-e2e/packages/ (aquarium-control_*_arm64.deb)
#   3. Host tools: qemu-system-aarch64, qemu-img, xz, ssh, ssh-keygen, python3
#
# Usage:
#   ./scripts/run_rpi_stage2.sh                       # Run automated Stage 2 closed-loop test & shut down VM
#   ./scripts/run_rpi_stage2.sh --keep-alive          # Keep VM running for live UI + HW mock injection
#   ./scripts/run_rpi_stage2.sh --bind-host 0.0.0.0 --keep-alive   # Allow LAN/mobile app access
#   ./scripts/run_rpi_stage2.sh --deb /path/to/pkg.deb --image /path/to/raspios.img.xz

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${E2E_ROOT}/.venv"
RESULTS_DIR="${E2E_ROOT}/build/test-results"

for tool in qemu-system-aarch64 qemu-img xz ssh ssh-keygen python3; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "ERROR: Required host tool '${tool}' not found in PATH." >&2
    echo "  macOS:         brew install qemu xz" >&2
    echo "  Debian/Ubuntu: sudo apt install qemu-system-arm qemu-utils xz-utils openssh-client python3-venv" >&2
    exit 1
  fi
done

if [[ ! -x "${VENV_DIR}/bin/pytest" || ! -x "${VENV_DIR}/bin/ansible-playbook" ]]; then
  echo "==> Creating local Python virtual environment in ${VENV_DIR}..."
  python3 -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install --upgrade pip
  "${VENV_DIR}/bin/pip" install -r "${E2E_ROOT}/vm/requirements.txt"
fi

mkdir -p "${RESULTS_DIR}" "${E2E_ROOT}/images" "${E2E_ROOT}/packages"

echo "==> Running Stage 2 Virtual Raspberry Pi 4B Closed-Loop Hardware E2E Suite..."
exec "${VENV_DIR}/bin/pytest" \
  -v -s \
  "${E2E_ROOT}/vm/tests/test_stage2_hardware_control.py" \
  --junitxml="${RESULTS_DIR}/TEST-rpi-stage2-hardware.xml" \
  "$@"
