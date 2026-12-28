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

set -euo pipefail

DB_HOST="${DB_HOST:-mariadb}"
DB_PORT="${DB_PORT:-3306}"
DB_USER="${DB_USER:-aquarium}"
DB_PASS="${DB_PASS:-4w4umx7AzdAwCXi7}"
DB_NAME="${DB_NAME:-aquarium}"
RAMDISK_DIR="/var/local/aquarium-ctrl"
MQ_PATH="/dev/mqueue/aquarium_control.6UXp"
CORE_CONFIG="/etc/aquarium_control/aquarium_control.toml"
SIM_CONFIG="/etc/aquarium_control/aquarium_control_test_server.toml"

echo "[core_entrypoint] Exporting aquarium_client binary into shared volume /opt/e2e-bin..."
mkdir -p /opt/e2e-bin
cp -f /usr/local/bin/aquarium_client /opt/e2e-bin/aquarium_client
chmod 755 /opt/e2e-bin/aquarium_client

echo "[core_entrypoint] Preparing RAM-disk telemetry directory ${RAMDISK_DIR}..."
mkdir -p "${RAMDISK_DIR}"
chmod 755 "${RAMDISK_DIR}"
rm -f "${RAMDISK_DIR}/aquarium-ctrl.pid"

echo "[core_entrypoint] Preparing POSIX message queue ${MQ_PATH}..."
if [[ ! -d /dev/mqueue ]]; then
  mkdir -p /dev/mqueue
  mount -t mqueue none /dev/mqueue || true
fi
rm -f "${MQ_PATH}"
touch "${MQ_PATH}"
chmod 0666 "${MQ_PATH}"

echo "[core_entrypoint] Seeding aquarium_control version row into MariaDB..."
version_out="$(/usr/local/bin/aquarium_control -v)"
echo "${version_out}"
v_major="$(echo "${version_out}" | awk '/Major:/ {print $2}')"
v_minor="$(echo "${version_out}" | awk '/Minor:/ {print $2}')"
v_build="$(echo "${version_out}" | awk '/Build:/ {print $2}')"
v_hash="$(echo "${version_out}" | awk '/Hash:/ {print $2}')"

mariadb -h "${DB_HOST}" -P "${DB_PORT}" -u "${DB_USER}" -p"${DB_PASS}" "${DB_NAME}" -e "
DELETE FROM version WHERE major=${v_major} AND minor=${v_minor} AND build=${v_build};
INSERT INTO version (major, minor, build, hash) VALUES (${v_major}, ${v_minor}, ${v_build}, '${v_hash}');
"
echo "[core_entrypoint] Registered version ${v_major}.${v_minor}.${v_build} (hash=${v_hash:0:12}...) in MariaDB."

sim_pid=""
core_pid=""

shutdown_handler() {
  echo "[core_entrypoint] Caught termination signal; stopping aquarium_control and aquarium_test_server..."
  if [[ -n "${core_pid}" ]] && kill -0 "${core_pid}" 2>/dev/null; then
    kill -TERM "${core_pid}" || true
    wait "${core_pid}" || true
  fi
  if [[ -n "${sim_pid}" ]] && kill -0 "${sim_pid}" 2>/dev/null; then
    kill -TERM "${sim_pid}" || true
    wait "${sim_pid}" || true
  fi
  exit 0
}
trap shutdown_handler SIGTERM SIGINT

echo "[core_entrypoint] Starting aquarium_test_server with ${SIM_CONFIG}..."
/usr/local/bin/aquarium_test_server "${SIM_CONFIG}" >/tmp/test_server.log 2>&1 &
sim_pid=$!

# Wait for TCP port 35000 (0x88B8) to enter LISTEN state (0A) in /proc/net/tcp
for attempt in $(seq 1 50); do
  if ! kill -0 "${sim_pid}" 2>/dev/null; then
    echo "[core_entrypoint] ERROR: aquarium_test_server exited prematurely!" >&2
    cat /tmp/test_server.log >&2
    exit 1
  fi
  if grep -q ":88B8 00000000:0000 0A" /proc/net/tcp 2>/dev/null; then
    echo "[core_entrypoint] aquarium_test_server listening on 127.0.0.1:35000 (attempt ${attempt})"
    break
  fi
  sleep 0.2
done

echo "[core_entrypoint] Starting aquarium_control with ${CORE_CONFIG}..."
/usr/local/bin/aquarium_control "${CORE_CONFIG}" &
core_pid=$!

# Ensure PID file becomes world-readable for www-data (aquarium_client)
for _ in $(seq 1 30); do
  if [[ -f "${RAMDISK_DIR}/aquarium-ctrl.pid" ]]; then
    chmod 644 "${RAMDISK_DIR}/aquarium-ctrl.pid" || true
    break
  fi
  sleep 0.2
done

wait "${core_pid}"
