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

"""Stage 1 Virtual Raspberry Pi 4B Deployment System Tests.

Scope (Stage 1):
  Verifies fresh Raspberry Pi OS (Trixie ARM64) provisioning, permanent RAM-disk
  setup, ARM64 Debian package installation, interactive database population and
  cleanup-event setup, CLI binary execution, and live Apache/PHP webserver +
  REST API reachability from the host. Does NOT start ``aquarium_control.service``
  (hardware-mocked closed-loop execution is Stage 2).
"""

from __future__ import annotations

import re

import requests

from conftest import DeployedRpiContext

EXPECTED_DB_TABLES = {
    "balling_log",
    "balling_set_vals",
    "data",
    "feed_log",
    "feed_profiles",
    "feed_schedule",
    "heating_set_vals",
    "heating_stats",
    "refill_log",
    "schedule",
    "users",
    "ventilation_set_vals",
    "version",
}

EXPECTED_CLEANUP_EVENTS = {
    "cleanup_old_balling_log_60d",
    "cleanup_old_data_30d",
    "cleanup_old_feed_log_90d",
    "cleanup_old_refill_log_60d",
    "cleanup_old_heating_stats_1000d",
}


def test_os_configuration_and_ramdisk(rpi_stage1: DeployedRpiContext) -> None:
    """Verify Raspberry Pi hardware overlays in /boot/firmware/config.txt and tmpfs RAM-disk."""
    vm = rpi_stage1.vm

    cfg = vm.ssh_run("cat /boot/firmware/config.txt").stdout
    for expected_line in (
        "dtparam=i2c_arm=on",
        "dtparam=spi=on",
        "dtoverlay=w1-gpio",
        "dtparam=watchdog=on",
    ):
        assert expected_line in cfg, f"Missing '{expected_line}' in /boot/firmware/config.txt"

    fstype = vm.ssh_run("findmnt -n -o FSTYPE /var/local/aquarium-ctrl").stdout.strip()
    assert fstype == "tmpfs", f"Expected /var/local/aquarium-ctrl on tmpfs, got: {fstype!r}"

    fstab = vm.ssh_run("cat /etc/fstab").stdout
    assert "/var/local/aquarium-ctrl" in fstab, "Missing persistent RAM-disk entry in /etc/fstab"


def test_debian_package_and_installed_artifacts(rpi_stage1: DeployedRpiContext) -> None:
    """Verify dpkg state, ARM64 binaries, config, web assets, and stopped systemd unit."""
    vm = rpi_stage1.vm

    # Accept either production (aquarium-control) or simulator (aquarium-control-simulator)
    dpkg_out = vm.ssh_run(
        "dpkg-query -W -f='${Package} ${Status}\\n' aquarium-control aquarium-control-simulator 2>/dev/null || true"
    ).stdout
    assert "install ok installed" in dpkg_out, f"Neither AquariumControl package installed:\n{dpkg_out}"
    is_simulator = "aquarium-control-simulator install ok installed" in dpkg_out

    # Required binaries installed and executable
    required_bins = [
        "/usr/local/bin/aquarium_control",
        "/usr/local/bin/aquarium_client",
        "/usr/local/bin/aquarium_users",
        "/usr/local/bin/aquariumcontrol_database_setup.sh",
        "/usr/local/bin/aquariumcontrol_database_cleanup_setup.sh",
    ]
    if is_simulator:
        required_bins.append("/usr/local/bin/aquarium_test_server")
    for bin_path in required_bins:
        res = vm.ssh_run(f"test -x {bin_path}", check=False)
        assert res.returncode == 0, f"Expected executable missing: {bin_path}"

    # Verify ARM64 binary executes natively inside the virtual Raspberry Pi 4B
    ver_out = vm.ssh_run("/usr/local/bin/aquarium_control --version").stdout
    assert re.search(r"Major:\s+\d+", ver_out), f"Unexpected --version output:\n{ver_out}"
    assert re.search(r"Hash:\s+[0-9a-f]{64}", ver_out), f"Missing SHA-256 hash in --version:\n{ver_out}"

    # Configuration and web assets
    for path in (
        "/etc/aquarium_control/aquarium_control.toml",
        "/var/www/html/api.php",
        "/var/www/html/db.php",
        "/var/www/html/functions.php",
        "/var/www/html/index.html",
        "/var/www/html/js/Chart.min.js",
        "/var/www/html/js/moment.min.js",
        "/var/www/html/js/vue.global.prod.js",
    ):
        res = vm.ssh_run(f"test -s {path}", check=False)
        assert res.returncode == 0, f"Expected non-empty deployed file missing: {path}"

    # Stage 1 boundary: service must be enabled for boot, but NOT running yet
    enabled = vm.ssh_run("systemctl is-enabled aquarium_control.service").stdout.strip()
    assert enabled == "enabled", f"Expected aquarium_control.service enabled, got: {enabled!r}"

    active = vm.ssh_run("systemctl is-active aquarium_control.service", check=False).stdout.strip()
    assert active != "active", "Stage 1 must not start aquarium_control.service"


def test_database_schema_version_users_and_cleanup_events(rpi_stage1: DeployedRpiContext) -> None:
    """Verify MariaDB schema, binary hash registration, user auth via aquarium_users, and events."""
    vm = rpi_stage1.vm
    db = rpi_stage1.db_name

    # 1. All 13 required tables exist
    tables_raw = vm.ssh_run(f"sudo mysql -N -D {db} -e 'SHOW TABLES;'").stdout
    tables = {line.strip() for line in tables_raw.splitlines() if line.strip()}
    missing = EXPECTED_DB_TABLES - tables
    assert not missing, f"Missing MariaDB tables: {sorted(missing)}"

    # 2. Registered binary hash matches aquarium_control --version
    ver_out = vm.ssh_run("/usr/local/bin/aquarium_control --version").stdout
    m = re.search(r"Hash:\s+([0-9a-f]{64})", ver_out)
    assert m is not None
    expected_hash = m.group(1)

    db_hash = vm.ssh_run(f"sudo mysql -N -D {db} -e 'SELECT hash FROM version LIMIT 1;'").stdout.strip()
    assert db_hash == expected_hash, f"DB version hash {db_hash!r} != binary hash {expected_hash!r}"

    # 3. User 'demo' verified end-to-end using the installed aquarium_users binary
    verify_res = vm.ssh_run(
        f"printf '%s\\n' '{rpi_stage1.web_pass}' | sudo /usr/local/bin/aquarium_users verify {rpi_stage1.web_user} --password-stdin"
    )
    assert verify_res.returncode == 0, f"aquarium_users verify failed: {verify_res.stderr}"

    # 4. Balling, heating, ventilation, and schedule rows populated
    balling_cnt = int(vm.ssh_run(f"sudo mysql -N -D {db} -e 'SELECT COUNT(*) FROM balling_set_vals;'").stdout.strip())
    heating_cnt = int(vm.ssh_run(f"sudo mysql -N -D {db} -e 'SELECT COUNT(*) FROM heating_set_vals;'").stdout.strip())
    vent_cnt = int(vm.ssh_run(f"sudo mysql -N -D {db} -e 'SELECT COUNT(*) FROM ventilation_set_vals;'").stdout.strip())
    sched_cnt = int(vm.ssh_run(f"sudo mysql -N -D {db} -e 'SELECT COUNT(*) FROM schedule;'").stdout.strip())
    assert balling_cnt == 3, f"Expected 3 balling_set_vals rows, got {balling_cnt}"
    assert heating_cnt == 1, f"Expected 1 heating_set_vals row, got {heating_cnt}"
    assert vent_cnt == 1, f"Expected 1 ventilation_set_vals row, got {vent_cnt}"
    assert sched_cnt == 4, f"Expected 4 schedule rows, got {sched_cnt}"

    # 5. MariaDB wait_timeout meets aquarium_control minimum (>= 100000s)
    wait_timeout = int(
        vm.ssh_run("sudo mysql -N -e 'SELECT @@GLOBAL.wait_timeout;'").stdout.strip()
    )
    assert wait_timeout >= 100000, f"Expected MariaDB wait_timeout >= 100000, got {wait_timeout}"

    # 6. Event scheduler active and all 5 retention cleanup events created
    sched_var = vm.ssh_run("sudo mysql -N -e \"SHOW VARIABLES LIKE 'event_scheduler';\"").stdout.strip()
    assert "ON" in sched_var, f"Expected event_scheduler=ON, got: {sched_var!r}"

    events_raw = vm.ssh_run(
        f"sudo mysql -N -e \"SELECT EVENT_NAME FROM information_schema.EVENTS WHERE EVENT_SCHEMA='{db}' AND STATUS='ENABLED';\""
    ).stdout
    events = {line.strip() for line in events_raw.splitlines() if line.strip()}
    missing_events = EXPECTED_CLEANUP_EVENTS - events
    assert not missing_events, f"Missing enabled MariaDB cleanup events: {sorted(missing_events)}"


def test_webserver_and_rest_api_reachable_from_host(rpi_stage1: DeployedRpiContext) -> None:
    """Verify the Dynamic Webpage and authenticated PHP REST API are reachable via port forward."""
    base = rpi_stage1.base_url

    # 1. Dynamic Webpage index HTML
    resp_index = requests.get(f"{base}/", timeout=20)
    assert resp_index.status_code == 200, f"GET / returned {resp_index.status_code}"
    assert "Aquarium" in resp_index.text or "vue" in resp_index.text.lower()

    # 2. REST API rejects unauthenticated access with 401
    resp_unauth = requests.get(f"{base}/api.php", params={"action": "check_auth"}, timeout=20)
    assert resp_unauth.status_code == 401, f"Expected 401 without auth, got {resp_unauth.status_code}"

    # 3. REST API accepts Basic Auth for user created during setup
    auth = (rpi_stage1.web_user, rpi_stage1.web_pass)
    resp_auth = requests.get(f"{base}/api.php", params={"action": "check_auth"}, auth=auth, timeout=20)
    assert resp_auth.status_code == 200, f"Expected 200 with Basic Auth, got {resp_auth.status_code}: {resp_auth.text}"

    # 4. REST API reads back configured heating setpoints from MariaDB
    resp_heat = requests.get(f"{base}/api.php", params={"action": "load_heating_set_vals"}, auth=auth, timeout=20)
    assert resp_heat.status_code == 200, f"load_heating_set_vals failed: {resp_heat.status_code} {resp_heat.text}"
    payload = resp_heat.json()
    row = payload[0] if isinstance(payload, list) else payload
    assert float(row["heatingSwitchOnTemp"]) == 24.0
    assert float(row["heatingSwitchOffTemp"]) == 25.5
