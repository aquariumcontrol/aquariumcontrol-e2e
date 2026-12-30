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

"""Stage 2 Virtual Raspberry Pi 4B Closed-Loop Hardware-Mocked System Tests.

Scope (Stage 2):
  Runs the unmodified production ARM64 ``aquarium_control`` daemon inside the
  virtualized Raspberry Pi 4B (in full hardware mode, ``use_simulator = false``)
  against controllable virtual hardware interfaces:
    - I2C Atlas Scientific OEM (water temperature 0x66, pH 0x63, EC 0x64)
    - 1-Wire DS18B20 (water + ambient temperature sysfs files)
    - GPIO 20 Tank Level Switch (memory-mapped BCM2711 GPLEV0 register)
    - Controllino Mega 8-byte XOR-checksummed serial relay actuator (/dev/ttyACM0)
    - System watchdog heartbeat (/run/aquarium-hw-mock/watchdog)

  Verifies end-to-end sensor ingestion (RAM-disk + MariaDB + PHP REST API)
  and closed-loop relay actuation for heating, ventilation, and water refill.
"""

from __future__ import annotations

import time
from typing import Callable, TypeVar

import requests

from conftest import Stage2RpiContext

T = TypeVar("T")


def _wait_until(
    predicate: Callable[[], T | None],
    *,
    timeout_sec: float,
    poll_interval: float = 1.0,
    description: str,
) -> T:
    deadline = time.monotonic() + timeout_sec
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            res = predicate()
            if res is not None:
                return res
        except Exception as exc:
            last_exc = exc
        time.sleep(poll_interval)
    extra = f" (last error: {last_exc})" if last_exc else ""
    raise AssertionError(f"Timed out after {timeout_sec}s waiting for: {description}{extra}")


def test_control_daemon_running_with_hardware_mocks_and_watchdog(rpi_stage2: Stage2RpiContext) -> None:
    """Verify aquarium_control.service runs in hardware mode, pets watchdog, and heartbeats Controllino."""
    vm = rpi_stage2.vm
    mock = rpi_stage2.hw_mock

    # 1. Both mock daemon and production control daemon are active
    assert vm.ssh_run("systemctl is-active aquarium_hw_mock.service").stdout.strip() == "active"
    assert vm.ssh_run("systemctl is-active aquarium_control.service").stdout.strip() == "active"

    # 2. Verify production binary is running in real hardware mode (use_simulator = false)
    toml_text = vm.ssh_run("cat /etc/aquarium_control/aquarium_control.toml").stdout
    assert "use_simulator = true" not in toml_text, "Stage 2 must run with use_simulator = false"

    # 3. Verify Watchdog thread is actively petting the watchdog file with '1'
    wd_state = _wait_until(
        lambda: s["watchdog"] if "1" in (s := mock.get_state())["watchdog"].get("tail", "") else None,
        timeout_sec=15,
        description="watchdog heartbeat '1' written by aquarium_control",
    )
    assert wd_state["size"] > 0

    # 4. Verify Controllino serial protocol receives valid 8-byte 'H' heartbeats with zero checksum errors
    ctrl = _wait_until(
        lambda: c if (c := mock.get_controllino())["heartbeat_count"] >= 1 else None,
        timeout_sec=20,
        description="Controllino serial heartbeat ('H') frame",
    )
    assert ctrl["bad_checksum_count"] == 0, f"Controllino received corrupted frames: {ctrl}"


def test_i2c_and_ds18b20_sensors_flow_to_ramdisk_database_and_rest_api(rpi_stage2: Stage2RpiContext) -> None:
    """Inject I2C Atlas Scientific OEM + DS18B20 values and verify RAM-disk, MariaDB, and REST API."""
    vm = rpi_stage2.vm
    mock = rpi_stage2.hw_mock
    auth = (rpi_stage2.web_user, rpi_stage2.web_pass)

    target_water_temp = 25.25
    target_ph = 8.21
    target_ec = 52400.0
    target_ambient_temp = 21.75

    mock.set_i2c(water_temp=target_water_temp, ph=target_ph, conductivity=target_ec, fault_mask=0)
    mock.set_ds18b20(water_temp=target_water_temp, ambient_temp=target_ambient_temp)

    # 1. Verify values appear in /var/local/aquarium-ctrl RAM-disk telemetry files
    def _ramdisk_matches() -> dict[str, float] | None:
        out = vm.ssh_run(
            "cat /var/local/aquarium-ctrl/atlsscntfc-temp "
            "/var/local/aquarium-ctrl/atlsscntfc-ph "
            "/var/local/aquarium-ctrl/atlsscntfc-conduc "
            "/var/local/aquarium-ctrl/ambtemp 2>/dev/null || true"
        ).stdout
        parts = out.split()
        if len(parts) < 4:
            return None
        vals = {
            "water_temp": float(parts[0]),
            "ph": float(parts[1]),
            "conductivity": float(parts[2]),
            "ambient_temp": float(parts[3]),
        }
        if (
            abs(vals["water_temp"] - target_water_temp) < 0.05
            and abs(vals["ph"] - target_ph) < 0.05
            and abs(vals["conductivity"] - target_ec) < 50.0
            and abs(vals["ambient_temp"] - target_ambient_temp) < 0.05
        ):
            return vals
        return None

    ramdisk_vals = _wait_until(
        _ramdisk_matches,
        timeout_sec=35,
        poll_interval=1.5,
        description="I2C + DS18B20 sensor readings propagated to RAM-disk files",
    )
    assert abs(ramdisk_vals["water_temp"] - target_water_temp) < 0.05

    # 2. Verify DataLogger persists readings to MariaDB `data` table
    def _db_matches() -> str | None:
        row = vm.ssh_run(
            f"sudo mysql -N -D {rpi_stage2.db_name} -e "
            "'SELECT water_temperature, ph_value, conductivity, ambient_temperature "
            "FROM data ORDER BY timestamp DESC LIMIT 1;'"
        ).stdout.strip()
        if not row:
            return None
        cols = [float(x) for x in row.split()]
        if (
            abs(cols[0] - target_water_temp) < 0.1
            and abs(cols[1] - target_ph) < 0.1
            and abs(cols[2] - target_ec) < 100.0
            and abs(cols[3] - target_ambient_temp) < 0.1
        ):
            return row
        return None

    _wait_until(
        _db_matches,
        timeout_sec=25,
        poll_interval=1.5,
        description="I2C + DS18B20 sensor readings persisted into MariaDB data table",
    )

    # 3. Verify PHP REST API serves live telemetry from RAM-disk to host clients
    resp = requests.get(
        f"{rpi_stage2.base_url}/api.php",
        params={"action": "load_overview_signals"},
        auth=auth,
        timeout=20,
    )
    assert resp.status_code == 200, f"load_overview_signals failed: {resp.status_code} {resp.text}"
    data = resp.json()
    assert abs(float(data["waterTemperature"]) - target_water_temp) < 0.05
    assert abs(float(data["phValue"]) - target_ph) < 0.05
    assert abs(float(data["conductivity"]) - target_ec) < 50.0
    assert abs(float(data["ambientTemperature"]) - target_ambient_temp) < 0.05


def test_heating_and_ventilation_actuate_controllino_relays(rpi_stage2: Stage2RpiContext) -> None:
    """Drive I2C water temperature low/high/nominal and assert Controllino heater & ventilation relays."""
    mock = rpi_stage2.hw_mock
    mock.reset_controllino_events()
    mock.set_tank_level(high=True)

    # Phase A: Cold water (22.0 °C < switch_on_temperature 24.0 °C) -> Heater ON, Ventilation OFF
    mock.set_i2c(water_temp=22.0)
    ctrl_heat = _wait_until(
        lambda: c
        if (c := mock.get_controllino())["devices"]["heater"] is True
        and c["devices"]["ventilation"] is False
        else None,
        timeout_sec=35,
        poll_interval=1.0,
        description="Controllino heater relay ON and ventilation relay OFF at 22.0 °C",
    )
    assert ctrl_heat["bad_checksum_count"] == 0

    # Phase B: Hot water (28.5 °C > ventilation switch_on_temperature 27.0 °C) -> Heater OFF, Ventilation ON
    mock.set_i2c(water_temp=28.5)
    ctrl_vent = _wait_until(
        lambda: c
        if (c := mock.get_controllino())["devices"]["heater"] is False
        and c["devices"]["ventilation"] is True
        else None,
        timeout_sec=35,
        poll_interval=1.0,
        description="Controllino heater relay OFF and ventilation relay ON at 28.5 °C",
    )
    assert ctrl_vent["bad_checksum_count"] == 0

    # Phase C: Nominal water (25.7 °C: > heating switch_off 25.5 °C, < ventilation switch_off 26.0 °C) -> Both OFF
    mock.set_i2c(water_temp=25.7)
    ctrl_idle = _wait_until(
        lambda: c
        if (c := mock.get_controllino())["devices"]["heater"] is False
        and c["devices"]["ventilation"] is False
        else None,
        timeout_sec=35,
        poll_interval=1.0,
        description="Controllino heater and ventilation relays both OFF at 25.7 °C",
    )
    assert ctrl_idle["bad_checksum_count"] == 0


def test_gpio_tank_level_switch_triggers_refill_on_controllino_and_logs_to_db(
    rpi_stage2: Stage2RpiContext,
) -> None:
    """Pull GPIO 20 tank level LOW -> verify Controllino refill_pump ON -> restore HIGH -> verify refill_log."""
    vm = rpi_stage2.vm
    mock = rpi_stage2.hw_mock
    auth = (rpi_stage2.web_user, rpi_stage2.web_pass)

    before_count = int(
        vm.ssh_run(f"sudo mysql -N -D {rpi_stage2.db_name} -e 'SELECT COUNT(*) FROM refill_log;'").stdout.strip()
    )

    # 1. Simulate low water level on GPIO 20 (reverse_gpio_logic=true -> pin HIGH)
    mock.set_tank_level(high=False)

    # 2. Wait for debounce + RefillControl to energize refill_pump (relay 11) on Controllino
    _wait_until(
        lambda: c if (c := mock.get_controllino())["devices"]["refill_pump"] is True else None,
        timeout_sec=30,
        poll_interval=0.5,
        description="Controllino refill_pump relay (ID 11) switched ON after GPIO 20 low level",
    )

    # 3. Restore water level to HIGH -> Refill finishes hysteresis volume and turns refill_pump OFF
    mock.set_tank_level(high=True)
    _wait_until(
        lambda: c if (c := mock.get_controllino())["devices"]["refill_pump"] is False else None,
        timeout_sec=30,
        poll_interval=0.5,
        description="Controllino refill_pump relay (ID 11) switched OFF after GPIO 20 restored HIGH",
    )

    # 4. Verify refill operation was recorded in MariaDB refill_log with aborted = 0
    def _refill_logged() -> tuple[int, float, int] | None:
        out = vm.ssh_run(
            f"sudo mysql -N -D {rpi_stage2.db_name} -e "
            "'SELECT COUNT(*), COALESCE(MAX(volume), 0), COALESCE(MIN(aborted), 1) FROM refill_log;'"
        ).stdout.strip()
        parts = out.split()
        if len(parts) == 3 and int(parts[0]) > before_count:
            return int(parts[0]), float(parts[1]), int(parts[2])
        return None

    cnt, max_vol, aborted_flag = _wait_until(
        _refill_logged,
        timeout_sec=25,
        poll_interval=1.0,
        description="Completed refill entry logged to MariaDB refill_log",
    )
    assert cnt > before_count
    assert max_vol > 0.0
    assert aborted_flag == 0, f"Expected non-aborted refill (aborted=0), got aborted={aborted_flag}"

    # 5. Verify REST API exposes the refill log entry including the 'aborted' field
    resp = requests.get(
        f"{rpi_stage2.base_url}/api.php",
        params={"action": "load_refill_log", "period": "24h"},
        auth=auth,
        timeout=20,
    )
    assert resp.status_code == 200, f"load_refill_log failed: {resp.status_code} {resp.text}"
    rows = resp.json()
    assert isinstance(rows, list) and len(rows) >= 1
    assert "aborted" in rows[0], f"Missing 'aborted' attribute in load_refill_log response: {rows[0]}"
    assert rows[0]["aborted"] is False
