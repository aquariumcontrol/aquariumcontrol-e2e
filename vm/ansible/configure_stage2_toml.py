#!/usr/bin/env python3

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

"""Section-aware TOML updater for Stage 2 virtual hardware E2E configuration.

Updates ``/etc/aquarium_control/aquarium_control.toml`` in place while
preserving comments, database credentials written by ``DEBIAN/postinst``, and
hardware mode (``use_simulator = false`` across all subsystems).
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

UPDATES: dict[str, dict[str, str]] = {
    "relay_manager": {
        "active": "true",
        "execute": "true",
        "use_simulator": "false",
        "use_gpio": "false",
    },
    "controllino_relay": {
        "active": "true",
        "port_name": '"/dev/ttyACM0"',
        "timeout_millis": "200",
        "controllino_processing_millis": "50",
        "heartbeat_interval_seconds": "5",
    },
    "data_logger": {
        "active": "true",
        "execute": "true",
        "logging_interval": "5",
        "initial_sleep_time_millis": "500",
    },
    "refill": {
        "active": "true",
        "execute": "true",
        "initial_wait_interval": "2",
        "check_interval": "2",
        "min_interval_last_refill": "5",
        "refill_pump_flow": "0.05",
        "additional_refill_volume": "0.1",
    },
    "tank_level_switch": {
        "active": "true",
        "execute": "true",
        "use_simulator": "false",
        "tank_level_switch_position_low_stabilization_count": "3",
        "reverse_gpio_logic": "true",
    },
    "heating": {
        "active": "true",
        "execute": "true",
        "switch_on_temperature": "24.0",
        "switch_off_temperature": "25.5",
        "set_value_check_interval": "5",
        "saw_tooth_profile_config": "{ phase1_length = 5, phase2_length = 2, phase3_length = 5, phase4_length = 2 }",
    },
    "ventilation": {
        "active": "true",
        "execute": "true",
        "switch_on_temperature": "27.0",
        "switch_off_temperature": "26.0",
        "set_value_check_interval": "5",
        "saw_tooth_profile_config": "{ phase1_length = 5, phase2_length = 2, phase3_length = 5, phase4_length = 2 }",
    },
    "sensor_manager": {
        "use_simulator": "false",
        "execute": "true",
        "source_water_temperature": '"atlas_scientific"',
        "source_ambient_temperature": '"ds18b20"',
    },
    "atlas_scientific": {
        "active": "true",
        "execute": "true",
        "sleep_time_millis_ph": "50",
        "sleep_time_millis_conductivity": "50",
        "sleep_time_millis_temperature": "50",
        "measurement_interval_millis": "1000",
    },
    "gpio_handler": {
        "use_simulator": "false",
    },
    "dht": {
        "active": "false",
        "execute": "false",
    },
    "i2c_interface": {
        "execute": "true",
    },
    "schedule_check": {
        "active": "true",
        "execute": "true",
        "schedule_check_interval": "10",
    },
    "watchdog": {
        "active": "true",
        "execute": "true",
        "watchdog_filename": '"/run/aquarium-hw-mock/watchdog"',
        "heartbeat_duration_millis": "1000",
    },
    "ds18b20": {
        "active": "true",
        "execute": "true",
        "measurement_pause_duration_millis": "1000",
        "system_driver_base_path": '"/run/aquarium-hw-mock/w1/"',
    },
    "ws2812b": {
        "active": "false",
    },
    "temperature_gradient": {
        "active": "true",
        "execute": "true",
        "sampling_interval": "2",
        "sample_size": "5",
    },
}

SECTION_RE = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")
KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)(\s*=\s*)([^#]*?)(\s*(?:#.*)?)$")


def update_toml(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    current_section: str | None = None
    seen_keys: dict[str, set[str]] = {}

    for line in lines:
        sec_m = SECTION_RE.match(line)
        if sec_m:
            current_section = sec_m.group(1)
            seen_keys.setdefault(current_section, set())
            out.append(line)
            continue

        if current_section in UPDATES:
            key_m = KEY_RE.match(line)
            if key_m:
                indent, key, eq, _old_val, trailing = key_m.groups()
                if key in UPDATES[current_section]:
                    new_val = UPDATES[current_section][key]
                    out.append(f"{indent}{key}{eq}{new_val}{trailing}")
                    seen_keys[current_section].add(key)
                    continue

        out.append(line)

    # Verify every expected key was found and updated
    missing: list[str] = []
    for sec, kv in UPDATES.items():
        for k in kv:
            if k not in seen_keys.get(sec, set()):
                missing.append(f"[{sec}].{k}")
    if missing:
        raise RuntimeError(f"Missing expected TOML keys in {path}: {', '.join(missing)}")

    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/etc/aquarium_control/aquarium_control.toml")
    args = parser.parse_args()
    update_toml(Path(args.config))
    print(f"[configure_stage2_toml] Updated {args.config} for Stage 2 hardware-mocked execution.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
