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

import pytest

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


def _run_ansible_stage1(vm: QemuRpi4bVm, deb_path: Path, web_user: str, web_pass: str) -> None:
    ansible_playbook = _find_ansible_playbook()
    inventory_path = vm.run_dir / "inventory.ini"
    inventory_path.write_text(
        "[rpi]\n"
        f"rpi4b ansible_host=127.0.0.1 ansible_port={vm.ssh_port} "
        f"ansible_user={vm.prepared.ssh_user} "
        f"ansible_ssh_private_key_file={vm.prepared.ssh_private_key}\n",
        encoding="utf-8",
    )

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

    vm.start(boot_timeout_sec=boot_timeout)
    try:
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
            display_host = "localhost" if bind_host in ("127.0.0.1", "0.0.0.0") else bind_host
            print("\n" + "=" * 76, flush=True)
            print("  --keep-alive active: Virtual Raspberry Pi 4B is running!", flush=True)
            print(f"  Dynamic Webpage : http://{display_host}:{http_port}/  (login: {web_user} / {web_pass})", flush=True)
            print(f"  REST API        : http://{display_host}:{http_port}/api.php?action=check_auth", flush=True)
            print(
                f"  SSH             : ssh -i {prepared.ssh_private_key} -p {ssh_port} {prepared.ssh_user}@127.0.0.1",
                flush=True,
            )
            print(
                f"  User TUI        : ssh -t -i {prepared.ssh_private_key} -p {ssh_port} {prepared.ssh_user}@127.0.0.1 sudo aquarium_users",
                flush=True,
            )
            print("  Press Ctrl+C to shut down the virtual Raspberry Pi cleanly.", flush=True)
            print("=" * 76, flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                print("\n[stage1] Ctrl+C received — shutting down VM...", flush=True)
        vm.stop()
