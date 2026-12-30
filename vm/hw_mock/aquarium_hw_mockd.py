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

"""Stage 2 Virtual Raspberry Pi 4B Hardware & Controllino Mock Daemon.

Runs inside the virtualized Raspberry Pi 4B (systemd service
``aquarium_hw_mock.service``) and provides controllable mock backing for all
four physical hardware interfaces used by the unmodified production ARM64
``aquarium_control`` binary:

  1. Atlas Scientific OEM I2C sensors (pH 0x63, EC 0x64, RTD Temp 0x66)
     via shared-memory ``/run/aquarium-hw-mock/i2c_state.bin``.
  2. DS18B20 1-Wire temperature sensors (water + ambient)
     via sysfs-compatible ``/run/aquarium-hw-mock/w1/28-<id>/w1_slave`` files.
  3. Tank level switch GPIO (BCM GPIO 20)
     via shared-memory 4 KiB ``/run/aquarium-hw-mock/gpiomem.bin`` (``GPLEV0``
     at offset 0x34).
  4. Controllino Mega USB-serial relay actuator (``/dev/ttyACM0`` PTY symlink)
     implementing the exact 8-byte XOR-checksummed serial protocol from
     ``AquariumControllino.ino`` (Set ``S``, Unset ``U``, Pulse ``P``,
     Status ``G``, Heartbeat ``H``, Checksum error ``C``, Command error ``E``).

Exposes an HTTP/JSON control and inspection API on port 19100 (forwarded by
QEMU to the host) so pytest or an interactive developer can inject sensor
values and inspect live Controllino relay states from outside the VM.
"""

from __future__ import annotations

import argparse
import collections
import json
import mmap
import os
import select
import signal
import struct
import sys
import threading
import time
import tty
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MOCK_DIR = Path("/run/aquarium-hw-mock")
GPIOMEM_PATH = MOCK_DIR / "gpiomem.bin"
I2C_STATE_PATH = MOCK_DIR / "i2c_state.bin"
W1_BASE_DIR = MOCK_DIR / "w1"
WATCHDOG_PATH = MOCK_DIR / "watchdog"
CONTROLLINO_LINK = Path("/dev/ttyACM0")

# Must match struct HwI2cState in libaquarium_hw_mock.c
I2C_MAGIC = 0x41514932  # "AQI2"
I2C_VERSION = 1
I2C_STRUCT_FMT = "<IIiIII10I"  # 64 bytes
I2C_STRUCT_SIZE = struct.calcsize(I2C_STRUCT_FMT)

# BCM2711 GPLEV0 register byte offset in /dev/gpiomem
GPLEV0_OFFSET = 0x34
TANK_LEVEL_GPIO_PIN = 20

# Default DS18B20 sensor IDs from aquarium_control.toml
DS18B20_WATER_ID = "a46e500a6461"
DS18B20_AMBIENT_ID = "9491510a6461"

# Default Controllino relay ID -> device mapping from aquarium_control.toml
RELAY_ID_TO_DEVICE: dict[int, str] = {
    2: "heater",
    3: "skimmer",
    4: "main_pump1",
    5: "main_pump2",
    6: "aux_pump1",
    7: "aux_pump2",
    8: "feeder",
    10: "ventilation",
    11: "refill_pump",
    12: "peristaltic_pump1",
    13: "peristaltic_pump2",
    14: "peristaltic_pump3",
    15: "peristaltic_pump4",
}


class HardwareMockState:
    """Thread-safe container for all virtual hardware state and Controllino I/O."""

    def __init__(self, reverse_gpio_logic: bool = True) -> None:
        self.lock = threading.RLock()
        self.reverse_gpio_logic = reverse_gpio_logic
        self._stop_event = threading.Event()

        # I2C Atlas Scientific OEM state
        self.i2c_water_temp = 25.0
        self.i2c_ph = 8.15
        self.i2c_conductivity = 53000.0
        self.i2c_fault_mask = 0

        # DS18B20 1-Wire state
        self.ds18b20_water_temp = 25.0
        self.ds18b20_water_crc_ok = True
        self.ds18b20_ambient_temp = 22.5
        self.ds18b20_ambient_crc_ok = True

        # GPIO tank level switch state (True = water level HIGH / normal)
        self.tank_level_high = True

        # Controllino relay state (matches safe defaults in AquariumControllino.ino:
        # all controlled relays start OFF / LOW)
        self.relays: dict[int, bool] = {i: False for i in range(16)}
        self.heartbeat_count = 0
        self.last_heartbeat_ts: float | None = None
        self.total_frames = 0
        self.bad_checksum_count = 0
        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=500)

        self._gpiomem_fd: int | None = None
        self._gpiomem_mm: mmap.mmap | None = None
        self._i2c_fd: int | None = None
        self._i2c_mm: mmap.mmap | None = None
        self._pty_master: int | None = None
        self._pty_slave: int | None = None
        self._pty_slave_path: str = ""
        self._controllino_thread: threading.Thread | None = None

    def start(self) -> None:
        MOCK_DIR.mkdir(parents=True, exist_ok=True)
        W1_BASE_DIR.mkdir(parents=True, exist_ok=True)

        # 1. Shared 4 KiB virtual /dev/gpiomem register file
        self._gpiomem_fd = os.open(str(GPIOMEM_PATH), os.O_RDWR | os.O_CREAT, 0o666)
        os.fchmod(self._gpiomem_fd, 0o666)
        os.ftruncate(self._gpiomem_fd, 4096)
        self._gpiomem_mm = mmap.mmap(self._gpiomem_fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        self._sync_gpiomem_locked()

        # 2. Shared 64-byte Atlas Scientific OEM I2C state file
        self._i2c_fd = os.open(str(I2C_STATE_PATH), os.O_RDWR | os.O_CREAT, 0o666)
        os.fchmod(self._i2c_fd, 0o666)
        os.ftruncate(self._i2c_fd, I2C_STRUCT_SIZE)
        self._i2c_mm = mmap.mmap(self._i2c_fd, I2C_STRUCT_SIZE, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        self._sync_i2c_locked()

        # 3. DS18B20 sysfs mock files
        self._sync_ds18b20_locked()

        # 4. Watchdog file in tmpfs
        WATCHDOG_PATH.touch(exist_ok=True)
        os.chmod(WATCHDOG_PATH, 0o666)

        # 5. Controllino PTY (/dev/ttyACM0)
        master_fd, slave_fd = os.openpty()
        tty.setraw(master_fd)
        tty.setraw(slave_fd)
        slave_path = os.ttyname(slave_fd)
        os.chmod(slave_path, 0o666)

        if CONTROLLINO_LINK.is_symlink() or CONTROLLINO_LINK.exists():
            CONTROLLINO_LINK.unlink()
        CONTROLLINO_LINK.symlink_to(slave_path)

        self._pty_master = master_fd
        self._pty_slave = slave_fd
        self._pty_slave_path = slave_path

        self._controllino_thread = threading.Thread(
            target=self._controllino_loop,
            name="controllino-mock",
            daemon=True,
        )
        self._controllino_thread.start()
        print(
            f"[hw_mockd] Ready: I2C={I2C_STATE_PATH}, GPIO={GPIOMEM_PATH}, "
            f"W1={W1_BASE_DIR}, Controllino={CONTROLLINO_LINK}->{slave_path}",
            flush=True,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._controllino_thread is not None:
            self._controllino_thread.join(timeout=2.0)
        for mm in (self._gpiomem_mm, self._i2c_mm):
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
        for fd in (self._gpiomem_fd, self._i2c_fd, self._pty_master, self._pty_slave):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if CONTROLLINO_LINK.is_symlink():
            try:
                CONTROLLINO_LINK.unlink()
            except OSError:
                pass

    # --- Synchronization helpers ---

    def _sync_gpiomem_locked(self) -> None:
        assert self._gpiomem_mm is not None
        # reverse_gpio_logic=True: tank level HIGH -> pin LOW (0), tank level LOW -> pin HIGH (1)
        pin_high = (not self.tank_level_high) if self.reverse_gpio_logic else self.tank_level_high
        gplev0 = struct.unpack_from("<I", self._gpiomem_mm, GPLEV0_OFFSET)[0]
        if pin_high:
            gplev0 |= 1 << TANK_LEVEL_GPIO_PIN
        else:
            gplev0 &= ~(1 << TANK_LEVEL_GPIO_PIN)
        struct.pack_into("<I", self._gpiomem_mm, GPLEV0_OFFSET, gplev0)

    def _sync_i2c_locked(self) -> None:
        assert self._i2c_mm is not None
        temp_milli = int(round(self.i2c_water_temp * 1000.0))
        ph_milli = max(0, int(round(self.i2c_ph * 1000.0)))
        ec_centi = max(0, int(round(self.i2c_conductivity * 100.0)))
        payload = struct.pack(
            I2C_STRUCT_FMT,
            I2C_MAGIC,
            I2C_VERSION,
            temp_milli,
            ph_milli,
            ec_centi,
            int(self.i2c_fault_mask) & 0xFFFFFFFF,
            *([0] * 10),
        )
        self._i2c_mm[0:I2C_STRUCT_SIZE] = payload

    @staticmethod
    def _write_w1_slave(sensor_id: str, temp_c: float, crc_ok: bool) -> None:
        sensor_dir = W1_BASE_DIR / f"28-{sensor_id}"
        sensor_dir.mkdir(parents=True, exist_ok=True)
        temp_milli = int(round(temp_c * 1000.0))
        crc_flag = "YES" if crc_ok else "NO"
        content = (
            f"91 01 4b 46 7f ff 0f 10 1a : crc=1a {crc_flag}\n"
            f"91 01 4b 46 7f ff 0f 10 1a t={temp_milli}\n"
        )
        tmp_file = sensor_dir / "w1_slave.tmp"
        dst_file = sensor_dir / "w1_slave"
        tmp_file.write_text(content, encoding="utf-8")
        os.replace(tmp_file, dst_file)

    def _sync_ds18b20_locked(self) -> None:
        self._write_w1_slave(DS18B20_WATER_ID, self.ds18b20_water_temp, self.ds18b20_water_crc_ok)
        self._write_w1_slave(DS18B20_AMBIENT_ID, self.ds18b20_ambient_temp, self.ds18b20_ambient_crc_ok)

    # --- Public mutation methods ---

    def update_i2c(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if "water_temp" in data:
                self.i2c_water_temp = float(data["water_temp"])
            if "ph" in data:
                self.i2c_ph = float(data["ph"])
            if "conductivity" in data:
                self.i2c_conductivity = float(data["conductivity"])
            if "fault_mask" in data:
                self.i2c_fault_mask = int(data["fault_mask"])
            self._sync_i2c_locked()
            return self.snapshot()["i2c"]

    def update_ds18b20(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if "water_temp" in data:
                self.ds18b20_water_temp = float(data["water_temp"])
            if "water_crc_ok" in data:
                self.ds18b20_water_crc_ok = bool(data["water_crc_ok"])
            if "ambient_temp" in data:
                self.ds18b20_ambient_temp = float(data["ambient_temp"])
            if "ambient_crc_ok" in data:
                self.ds18b20_ambient_crc_ok = bool(data["ambient_crc_ok"])
            self._sync_ds18b20_locked()
            return self.snapshot()["ds18b20"]

    def update_tank_level(self, high: bool) -> dict[str, Any]:
        with self.lock:
            self.tank_level_high = bool(high)
            self._sync_gpiomem_locked()
            return self.snapshot()["gpio"]

    def reset_controllino_events(self) -> None:
        with self.lock:
            self.events.clear()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            pin_high = (not self.tank_level_high) if self.reverse_gpio_logic else self.tank_level_high
            devices = {
                name: bool(self.relays.get(rid, False))
                for rid, name in RELAY_ID_TO_DEVICE.items()
            }
            wd_info: dict[str, Any] = {"exists": WATCHDOG_PATH.is_file()}
            if WATCHDOG_PATH.is_file():
                st = WATCHDOG_PATH.stat()
                raw = WATCHDOG_PATH.read_text(encoding="utf-8", errors="replace")
                wd_info.update({
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "tail": raw[-64:],
                })

            return {
                "i2c": {
                    "water_temp": self.i2c_water_temp,
                    "ph": self.i2c_ph,
                    "conductivity": self.i2c_conductivity,
                    "fault_mask": self.i2c_fault_mask,
                },
                "ds18b20": {
                    "water_temp": self.ds18b20_water_temp,
                    "water_crc_ok": self.ds18b20_water_crc_ok,
                    "ambient_temp": self.ds18b20_ambient_temp,
                    "ambient_crc_ok": self.ds18b20_ambient_crc_ok,
                },
                "gpio": {
                    "tank_level_high": self.tank_level_high,
                    "gpio20_pin_high": pin_high,
                    "reverse_gpio_logic": self.reverse_gpio_logic,
                },
                "controllino": {
                    "tty": str(CONTROLLINO_LINK),
                    "pts": self._pty_slave_path,
                    "relays": {str(k): v for k, v in self.relays.items()},
                    "devices": devices,
                    "heartbeat_count": self.heartbeat_count,
                    "last_heartbeat_ts": self.last_heartbeat_ts,
                    "total_frames": self.total_frames,
                    "bad_checksum_count": self.bad_checksum_count,
                    "events": list(self.events),
                },
                "watchdog": wd_info,
            }

    # --- Controllino 8-byte XOR-checksummed serial protocol ---

    @staticmethod
    def _check_frame(frame: bytes) -> bool:
        return (
            len(frame) == 8
            and (frame[0] ^ frame[1] ^ frame[2]) == frame[3]
            and (frame[4] ^ frame[5] ^ frame[6]) == frame[7]
        )

    @staticmethod
    def _with_checksums(buf: bytearray) -> bytes:
        buf[3] = buf[0] ^ buf[1] ^ buf[2]
        buf[7] = buf[4] ^ buf[5] ^ buf[6]
        return bytes(buf)

    @staticmethod
    def _bitmap_byte(states: list[bool]) -> int:
        val = 0
        for b in states[:8]:
            val = (val << 1) | (1 if b else 0)
        return val

    def _handle_controllino_frame(self, frame: bytes) -> bytes | None:
        now = time.time()
        with self.lock:
            self.total_frames += 1
            if not self._check_frame(frame):
                self.bad_checksum_count += 1
                self.events.append({"ts": now, "cmd": "BAD_CHECKSUM", "raw": list(frame)})
                return self._with_checksums(bytearray([ord("C"), 0, 0, 0, 0, 0, 0, 0]))

            cmd = chr(frame[0])
            relay_id = frame[1]
            payload = (frame[4] << 8) | frame[5]
            device = RELAY_ID_TO_DEVICE.get(relay_id, f"relay_{relay_id}")

            if cmd == "S":
                if 0 <= relay_id < 16:
                    self.relays[relay_id] = True
                self.events.append({"ts": now, "cmd": "S", "relay_id": relay_id, "device": device, "state": True})
                return frame
            if cmd == "U":
                if 0 <= relay_id < 16:
                    self.relays[relay_id] = False
                self.events.append({"ts": now, "cmd": "U", "relay_id": relay_id, "device": device, "state": False})
                return frame
            if cmd == "P":
                if 0 <= relay_id < 16:
                    self.relays[relay_id] = False
                self.events.append({
                    "ts": now,
                    "cmd": "P",
                    "relay_id": relay_id,
                    "device": device,
                    "duration_ms": payload,
                })
                return frame
            if cmd == "G":
                reply = bytearray(frame)
                state_list = [self.relays.get(i, False) for i in range(16)]
                reply[4] = self._bitmap_byte(state_list[0:8])
                reply[5] = self._bitmap_byte(state_list[8:16])
                self.events.append({"ts": now, "cmd": "G", "bitmap_lo": reply[4], "bitmap_hi": reply[5]})
                return self._with_checksums(reply)
            if cmd == "H":
                # Matches AquariumControllino.ino: no response for heartbeat!
                self.heartbeat_count += 1
                self.last_heartbeat_ts = now
                return None

            # Unknown command -> 'E'
            reply = bytearray(frame)
            reply[0] = ord("E")
            self.events.append({"ts": now, "cmd": f"UNKNOWN({frame[0]})", "relay_id": relay_id})
            return self._with_checksums(reply)

    def _controllino_loop(self) -> None:
        assert self._pty_master is not None
        buf = bytearray()
        while not self._stop_event.is_set():
            try:
                rlist, _, _ = select.select([self._pty_master], [], [], 0.2)
            except OSError:
                break
            if not rlist:
                continue
            try:
                chunk = os.read(self._pty_master, 64)
            except OSError:
                time.sleep(0.05)
                continue
            if not chunk:
                continue
            buf.extend(chunk)
            while len(buf) >= 8:
                frame = bytes(buf[:8])
                del buf[:8]
                reply = self._handle_controllino_frame(frame)
                if reply is not None:
                    try:
                        os.write(self._pty_master, reply)
                    except OSError:
                        pass


def make_handler(state: HardwareMockState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "tty": str(CONTROLLINO_LINK)})
            elif self.path == "/state":
                self._send_json(200, state.snapshot())
            elif self.path == "/controllino":
                self._send_json(200, state.snapshot()["controllino"])
            else:
                self._send_json(404, {"error": f"Unknown endpoint: {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                return

            if self.path == "/i2c":
                self._send_json(200, state.update_i2c(body))
            elif self.path == "/ds18b20":
                self._send_json(200, state.update_ds18b20(body))
            elif self.path == "/gpio/tank_level":
                if "high" not in body:
                    self._send_json(400, {"error": "Missing boolean field 'high'"})
                    return
                self._send_json(200, state.update_tank_level(bool(body["high"])))
            elif self.path == "/controllino/reset_events":
                state.reset_controllino_events()
                self._send_json(200, {"status": "cleared"})
            else:
                self._send_json(404, {"error": f"Unknown endpoint: {self.path}"})

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="AquariumControl Stage 2 Hardware & Controllino Mock Daemon")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=19100)
    args = parser.parse_args()

    state = HardwareMockState(reverse_gpio_logic=True)
    state.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"[hw_mockd] Control HTTP API listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        state.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
