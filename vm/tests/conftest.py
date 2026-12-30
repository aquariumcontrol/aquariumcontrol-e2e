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

"""Pytest fixtures for virtualized Raspberry Pi 4B (QEMU + Ansible) E2E tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import requests

VM_DIR = Path(__file__).resolve().parent.parent
if str(VM_DIR) not in sys.path:
    sys.path.insert(0, str(VM_DIR))

from qemu_rpi4b import (  # noqa: E402
    DEFAULT_WORK_DIR,
    QemuRpi4bVm,
    check_host_tools,
    discover_deb,
    discover_image,
    prepare_base_image,
)

ANSIBLE_DIR = VM_DIR / "ansible"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("rpi-vm", "Virtualized Raspberry Pi 4B E2E options")
    group.addoption(
        "--image",
        action="store",
        default=None,
        help="Path to local Raspberry Pi OS .img or .img.xz (default: auto-discover in images/)",
    )
    group.addoption(
        "--deb",
        action="store",
        default=None,
        help="Path to AquariumControl ARM64 .deb package (default: auto-discover in packages/)",
    )
    group.addoption(
        "--ssh-port",
        action="store",
        type=int,
        default=int(os.environ.get("RPI_SSH_PORT", "12222")),
        help="Host port forwarded to guest SSH port 22 (default: 12222)",
    )
    group.addoption(
        "--http-port",
        action="store",
        type=int,
        default=int(os.environ.get("RPI_HTTP_PORT", "18082")),
        help="Host port forwarded to guest Apache HTTP port 80 (default: 18082)",
    )
    group.addoption(
        "--mock-port",
        action="store",
        type=int,
        default=int(os.environ.get("RPI_MOCK_PORT", "19100")),
        help="Host port forwarded to Stage 2 guest hardware mock API port 19100 (default: 19100)",
    )
    group.addoption(
        "--bind-host",
        action="store",
        default=os.environ.get("RPI_BIND_HOST", "127.0.0.1"),
        help="Host bind address for port forwards (use 0.0.0.0 for LAN/mobile access; default: 127.0.0.1)",
    )
    group.addoption(
        "--nic-model",
        action="store",
        default=os.environ.get("RPI_NIC_MODEL", "bcm2838-genet"),
        choices=["bcm2838-genet", "usb-net"],
        help="QEMU raspi4b virtual NIC model (default: bcm2838-genet)",
    )
    group.addoption(
        "--boot-timeout",
        action="store",
        type=int,
        default=int(os.environ.get("RPI_BOOT_TIMEOUT", "480")),
        help="Max seconds to wait for Raspberry Pi OS first boot + SSH (default: 480)",
    )
    group.addoption(
        "--keep-alive",
        action="store_true",
        default=os.environ.get("KEEP_ALIVE", "0") == "1",
        help="Keep the virtual Raspberry Pi running after tests finish until Ctrl+C",
    )


@dataclass
class DeployedRpiContext:
    vm: QemuRpi4bVm
    image_path: Path
    deb_path: Path
    base_url: str
    web_user: str
    web_pass: str
    db_name: str


class HardwareMockClient:
    """Host-side HTTP client for the Stage 2 guest ``aquarium_hw_mockd`` API."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def health(self) -> dict[str, Any]:
        resp = requests.get(f"{self.base_url}/health", timeout=10)
        resp.raise_for_status()
        return resp.json()

    def get_state(self) -> dict[str, Any]:
        resp = requests.get(f"{self.base_url}/state", timeout=10)
        resp.raise_for_status()
        return resp.json()

    def get_controllino(self) -> dict[str, Any]:
        resp = requests.get(f"{self.base_url}/controllino", timeout=10)
        resp.raise_for_status()
        return resp.json()

    def set_i2c(
        self,
        *,
        water_temp: float | None = None,
        ph: float | None = None,
        conductivity: float | None = None,
        fault_mask: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if water_temp is not None:
            payload["water_temp"] = water_temp
        if ph is not None:
            payload["ph"] = ph
        if conductivity is not None:
            payload["conductivity"] = conductivity
        if fault_mask is not None:
            payload["fault_mask"] = fault_mask
        resp = requests.post(f"{self.base_url}/i2c", json=payload, timeout=10)
        resp.raise_for_status()
        return resp.json()

    def set_ds18b20(
        self,
        *,
        water_temp: float | None = None,
        water_crc_ok: bool | None = None,
        ambient_temp: float | None = None,
        ambient_crc_ok: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if water_temp is not None:
            payload["water_temp"] = water_temp
        if water_crc_ok is not None:
            payload["water_crc_ok"] = water_crc_ok
        if ambient_temp is not None:
            payload["ambient_temp"] = ambient_temp
        if ambient_crc_ok is not None:
            payload["ambient_crc_ok"] = ambient_crc_ok
        resp = requests.post(f"{self.base_url}/ds18b20", json=payload, timeout=10)
        resp.raise_for_status()
        return resp.json()

    def set_tank_level(self, *, high: bool) -> dict[str, Any]:
        resp = requests.post(f"{self.base_url}/gpio/tank_level", json={"high": bool(high)}, timeout=10)
        resp.raise_for_status()
        return resp.json()

    def reset_controllino_events(self) -> None:
        resp = requests.post(f"{self.base_url}/controllino/reset_events", json={}, timeout=10)
        resp.raise_for_status()


@dataclass
class Stage2RpiContext(DeployedRpiContext):
    hw_mock: HardwareMockClient
    mock_url: str


def _find_ansible_playbook() -> str:
    # Prefer ansible-playbook inside the active Python venv without resolving
    # the python symlink (which points outside .venv into Homebrew/system Python).
    for candidate in (
        Path(sys.executable).parent / "ansible-playbook",
        Path(sys.prefix) / "bin" / "ansible-playbook",
    ):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("ansible-playbook")
    if found:
        return found
    raise RuntimeError(
        "ansible-playbook not found. Install VM dependencies into .venv:\n"
        "  python3 -m venv .venv && .venv/bin/pip install -r vm/requirements.txt"
    )


def _write_inventory(vm: QemuRpi4bVm) -> Path:
    inventory_path = vm.run_dir / "inventory.ini"
    inventory_path.write_text(
        "[rpi]\n"
        f"rpi4b ansible_host=127.0.0.1 ansible_port={vm.ssh_port} "
        f"ansible_user={vm.prepared.ssh_user} "
        f"ansible_ssh_private_key_file={vm.prepared.ssh_private_key}\n",
        encoding="utf-8",
    )
    return inventory_path


def _run_ansible_stage1(vm: QemuRpi4bVm, deb_path: Path, web_user: str, web_pass: str) -> None:
    ansible_playbook = _find_ansible_playbook()
    inventory_path = _write_inventory(vm)

    env = os.environ.copy()
    env["ANSIBLE_CONFIG"] = str(ANSIBLE_DIR / "ansible.cfg")

    cmd = [
        ansible_playbook,
        "-i",
        str(inventory_path),
        str(ANSIBLE_DIR / "deploy_stage1.yml"),
        "-e",
        f"deb_path={deb_path}",
        "-e",
        f"web_user={web_user}",
        "-e",
        f"web_pass={web_pass}",
    ]
    print(f"\n[stage1] Running Ansible Stage 1 deployment playbook ({deb_path.name})...", flush=True)
    subprocess.run(cmd, env=env, check=True)


def _run_ansible_stage2(vm: QemuRpi4bVm) -> None:
    ansible_playbook = _find_ansible_playbook()
    inventory_path = _write_inventory(vm)

    env = os.environ.copy()
    env["ANSIBLE_CONFIG"] = str(ANSIBLE_DIR / "ansible.cfg")

    cmd = [
        ansible_playbook,
        "-i",
        str(inventory_path),
        str(ANSIBLE_DIR / "deploy_stage2.yml"),
    ]
    print("\n[stage2] Running Ansible Stage 2 hardware-mock & control startup playbook...", flush=True)
    subprocess.run(cmd, env=env, check=True)


def _keep_alive_loop(
    vm: QemuRpi4bVm,
    *,
    bind_host: str,
    web_user: str,
    web_pass: str,
    mock_port: int | None = None,
) -> None:
    display_host = "localhost" if bind_host in ("127.0.0.1", "0.0.0.0") else bind_host
    print("\n" + "=" * 78, flush=True)
    print("  --keep-alive active: Virtual Raspberry Pi 4B is running!", flush=True)
    print(f"  Dynamic Webpage : http://{display_host}:{vm.http_port}/  (login: {web_user} / {web_pass})", flush=True)
    print(f"  REST API        : http://{display_host}:{vm.http_port}/api.php?action=check_auth", flush=True)
    if mock_port is not None:
        print(f"  HW Mock State   : http://{display_host}:{mock_port}/state", flush=True)
        print(
            f"  Inject Temp     : curl -X POST http://{display_host}:{mock_port}/i2c "
            "-H 'Content-Type: application/json' -d '{\"water_temp\": 22.0}'",
            flush=True,
        )
        print(
            f"  Inject Level    : curl -X POST http://{display_host}:{mock_port}/gpio/tank_level "
            "-H 'Content-Type: application/json' -d '{\"high\": false}'",
            flush=True,
        )
    print(
        f"  SSH             : ssh -i {vm.prepared.ssh_private_key} -p {vm.ssh_port} {vm.prepared.ssh_user}@127.0.0.1",
        flush=True,
    )
    print(
        f"  User TUI        : ssh -t -i {vm.prepared.ssh_private_key} -p {vm.ssh_port} {vm.prepared.ssh_user}@127.0.0.1 sudo aquarium_users",
        flush=True,
    )
    print("  Press Ctrl+C to shut down the virtual Raspberry Pi cleanly.", flush=True)
    print("=" * 78, flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[vm] Ctrl+C received — shutting down VM...", flush=True)


@pytest.fixture(scope="session")
def rpi_stage1(request: pytest.FixtureRequest) -> DeployedRpiContext:
    """Boot a fresh virtual Raspberry Pi 4B, run Stage 1 Ansible deployment, and yield context."""
    check_host_tools()

    image_path = discover_image(request.config.getoption("--image"))
    deb_path = discover_deb(request.config.getoption("--deb"))
    ssh_port: int = request.config.getoption("--ssh-port")
    http_port: int = request.config.getoption("--http-port")
    bind_host: str = request.config.getoption("--bind-host")
    nic_model: str = request.config.getoption("--nic-model")
    boot_timeout: int = request.config.getoption("--boot-timeout")
    keep_alive: bool = request.config.getoption("--keep-alive")

    web_user = "demo"
    web_pass = "demo1234"
    db_name = "aquarium"

    prepared = prepare_base_image(image_path, work_dir=DEFAULT_WORK_DIR)
    vm = QemuRpi4bVm(
        prepared=prepared,
        work_dir=DEFAULT_WORK_DIR,
        ssh_port=ssh_port,
        http_port=http_port,
        bind_host=bind_host,
        nic_model=nic_model,
    )

    try:
        vm.start(boot_timeout_sec=boot_timeout)
        _run_ansible_stage1(vm, deb_path=deb_path, web_user=web_user, web_pass=web_pass)
        ctx = DeployedRpiContext(
            vm=vm,
            image_path=image_path,
            deb_path=deb_path,
            base_url=f"http://127.0.0.1:{http_port}",
            web_user=web_user,
            web_pass=web_pass,
            db_name=db_name,
        )
        yield ctx
    except Exception as exc:
        print(f"\n[stage1] ERROR during Stage 1 setup/deployment: {exc}", flush=True)
        raise
    finally:
        if keep_alive:
            _keep_alive_loop(vm, bind_host=bind_host, web_user=web_user, web_pass=web_pass)
        vm.stop()


@pytest.fixture(scope="session")
def rpi_stage2(request: pytest.FixtureRequest) -> Stage2RpiContext:
    """Boot a fresh virtual Raspberry Pi 4B, deploy Stage 1 + Stage 2 mocks, and start control."""
    check_host_tools()

    image_path = discover_image(request.config.getoption("--image"))
    deb_path = discover_deb(request.config.getoption("--deb"))
    ssh_port: int = request.config.getoption("--ssh-port")
    http_port: int = request.config.getoption("--http-port")
    mock_port: int = request.config.getoption("--mock-port")
    bind_host: str = request.config.getoption("--bind-host")
    nic_model: str = request.config.getoption("--nic-model")
    boot_timeout: int = request.config.getoption("--boot-timeout")
    keep_alive: bool = request.config.getoption("--keep-alive")

    web_user = "demo"
    web_pass = "demo1234"
    db_name = "aquarium"

    prepared = prepare_base_image(image_path, work_dir=DEFAULT_WORK_DIR)
    vm = QemuRpi4bVm(
        prepared=prepared,
        work_dir=DEFAULT_WORK_DIR,
        ssh_port=ssh_port,
        http_port=http_port,
        mock_port=mock_port,
        bind_host=bind_host,
        nic_model=nic_model,
    )

    try:
        vm.start(boot_timeout_sec=boot_timeout)
        _run_ansible_stage1(vm, deb_path=deb_path, web_user=web_user, web_pass=web_pass)
        _run_ansible_stage2(vm)
        mock_url = f"http://127.0.0.1:{mock_port}"
        ctx = Stage2RpiContext(
            vm=vm,
            image_path=image_path,
            deb_path=deb_path,
            base_url=f"http://127.0.0.1:{http_port}",
            web_user=web_user,
            web_pass=web_pass,
            db_name=db_name,
            hw_mock=HardwareMockClient(mock_url),
            mock_url=mock_url,
        )
        yield ctx
    except Exception as exc:
        print(f"\n[stage2] ERROR during Stage 2 setup/deployment: {exc}", flush=True)
        raise
    finally:
        if keep_alive:
            _keep_alive_loop(
                vm,
                bind_host=bind_host,
                web_user=web_user,
                web_pass=web_pass,
                mock_port=mock_port,
            )
        vm.stop()
