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

"""QEMU Raspberry Pi 4B (``-M raspi4b``) virtual machine manager for E2E tests.

Cross-platform (macOS Apple Silicon / Intel and Linux PC):
  * Decompresses a user-provided local Raspberry Pi OS ``.img.xz`` (or uses an
    uncompressed ``.img``) into a cached base image under ``build/vm/base/``
    without ever modifying the original file in ``images/``.
  * Extracts ``kernel8.img``, ``initramfs8``, ``bcm2711-rpi-4-b.dtb``, and the
    ``root=PARTUUID=...`` parameter from ``cmdline.txt`` using pure Python
    (:mod:`fat32_boot`).
  * Seeds Raspberry Pi OS Trixie cloud-init (``user-data`` + ``network-config``)
    in the cached base image with an ephemeral SSH key and DHCP networking.
  * Launches ``qemu-system-aarch64 -M raspi4b`` against a fresh per-run
    ``qcow2`` copy-on-write overlay with user-mode SSH and HTTP port forwarding.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from fat32_boot import Fat32BootPartition

E2E_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGES_DIR = E2E_ROOT / "images"
DEFAULT_PACKAGES_DIR = E2E_ROOT / "packages"
DEFAULT_WORK_DIR = E2E_ROOT / "build" / "vm"

# QEMU raspi4b SD card controller requires a power-of-2 disk size (16 GiB gives
# plenty of room for Apache, PHP, MariaDB, and dpkg unpacking).
TARGET_DISK_SIZE_BYTES = 16 * 1024 * 1024 * 1024


def discover_image(explicit_path: str | None = None) -> Path:
    """Locate the prerequisite Raspberry Pi OS image (``.img`` or ``.img.xz``)."""
    candidate = explicit_path or os.environ.get("RPI_IMAGE_PATH")
    if candidate:
        p = Path(candidate).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Configured Raspberry Pi OS image not found: {p}")
        return p

    if DEFAULT_IMAGES_DIR.is_dir():
        matches = sorted(
            [p for p in DEFAULT_IMAGES_DIR.iterdir() if p.is_file() and (p.name.endswith(".img") or p.name.endswith(".img.xz"))],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return matches[0]

    raise FileNotFoundError(
        f"No Raspberry Pi OS image (.img or .img.xz) found in {DEFAULT_IMAGES_DIR}.\n"
        f"Place a 64-bit Raspberry Pi OS Trixie image in {DEFAULT_IMAGES_DIR} "
        "or pass --image / RPI_IMAGE_PATH."
    )


def discover_deb(explicit_path: str | None = None) -> Path:
    """Locate the prerequisite AquariumControl ARM64 Debian package (``.deb``)."""
    candidate = explicit_path or os.environ.get("RPI_DEB_PATH")
    if candidate:
        p = Path(candidate).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Configured Debian package not found: {p}")
        return p

    search_dirs = [DEFAULT_PACKAGES_DIR, E2E_ROOT.parent / "aquariumcontrol-debian" / "dist"]
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        # Prefer production arm64 package if multiple .deb files are present
        prod_matches = sorted(
            directory.glob("aquarium-control_[0-9]*_arm64.deb"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if prod_matches:
            return prod_matches[0]
        any_matches = sorted(
            directory.glob("aquarium-control*_arm64.deb"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if any_matches:
            return any_matches[0]

    raise FileNotFoundError(
        f"No AquariumControl ARM64 .deb package found in {DEFAULT_PACKAGES_DIR}.\n"
        f"Copy your built aquarium-control_<version>_arm64.deb into {DEFAULT_PACKAGES_DIR}/ "
        "or pass --deb / RPI_DEB_PATH."
    )


def check_host_tools() -> None:
    """Verify required host binaries exist on PATH (works on macOS and Linux)."""
    missing = [
        tool
        for tool in ("qemu-system-aarch64", "qemu-img", "xz", "ssh", "ssh-keygen")
        if shutil.which(tool) is None
    ]
    if missing:
        raise RuntimeError(
            "Missing required host tools: "
            + ", ".join(missing)
            + "\n  macOS: brew install qemu xz\n  Debian/Ubuntu: sudo apt install qemu-system-arm qemu-utils xz-utils openssh-client"
        )


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def _ensure_ssh_keypair(work_dir: Path) -> tuple[Path, str]:
    """Create (or reuse) an ephemeral ed25519 SSH keypair inside ``work_dir``."""
    work_dir.mkdir(parents=True, exist_ok=True)
    priv_key = work_dir / "id_ed25519"
    pub_key = work_dir / "id_ed25519.pub"
    if not priv_key.exists() or not pub_key.exists():
        priv_key.unlink(missing_ok=True)
        pub_key.unlink(missing_ok=True)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "aquariumcontrol-e2e-vm", "-f", str(priv_key)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    os.chmod(priv_key, 0o600)
    return priv_key, pub_key.read_text(encoding="utf-8").strip()


def _build_cloud_init_user_data(ssh_pubkey: str, ssh_user: str = "pi") -> bytes:
    """Generate a compact Raspberry Pi OS Trixie cloud-init ``user-data`` payload."""
    yaml_text = f"""#cloud-config
hostname: aquarium-rpi-test
manage_etc_hosts: true
ssh_pwauth: true
disable_root: false
users:
  - name: {ssh_user}
    gecos: AquariumControl E2E Test User
    groups: [adm, dialout, cdrom, sudo, audio, video, plugdev, games, users, input, render, netdev, gpio, i2c, spi]
    shell: /bin/bash
    lock_passwd: false
    plain_text_passwd: aquarium
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys:
      - {ssh_pubkey}
runcmd:
  - [systemctl, enable, --now, ssh]
  - [systemctl, stop, apt-daily.timer, apt-daily-upgrade.timer]
"""
    return yaml_text.encode("utf-8")


def _build_cloud_init_network_config() -> bytes:
    """Generate netplan v2 config enabling DHCP on both GENET (eth0/end0) and USB NICs."""
    yaml_text = """network:
  version: 2
  ethernets:
    wired_e:
      match:
        name: "e*"
      dhcp4: true
      optional: true
    wired_u:
      match:
        name: "u*"
      dhcp4: true
      optional: true
"""
    return yaml_text.encode("utf-8")


@dataclass
class PreparedImage:
    base_img: Path
    kernel_path: Path
    initrd_path: Path
    dtb_path: Path
    kernel_append: str
    ssh_private_key: Path
    ssh_user: str


def prepare_base_image(source_image: Path, work_dir: Path = DEFAULT_WORK_DIR, ssh_user: str = "pi") -> PreparedImage:
    """Prepare and cache a boot-ready raw base image + extracted kernel/DTB/initrd.

    The original user-supplied file in ``images/`` is never modified.
    """
    base_dir = work_dir / "base"
    boot_dir = work_dir / "boot"
    base_dir.mkdir(parents=True, exist_ok=True)
    boot_dir.mkdir(parents=True, exist_ok=True)

    ssh_priv_key, ssh_pubkey = _ensure_ssh_keypair(work_dir)
    pubkey_sha = hashlib.sha256(ssh_pubkey.encode("utf-8")).hexdigest()[:16]

    stem = source_image.name[:-7] if source_image.name.endswith(".img.xz") else source_image.stem
    base_img = base_dir / f"{stem}.img"
    meta_file = base_dir / f"{stem}.meta.json"

    src_stat = source_image.stat()
    expected_meta = {
        "source_name": source_image.name,
        "source_size": src_stat.st_size,
        "source_mtime_ns": src_stat.st_mtime_ns,
        "ssh_user": ssh_user,
        "pubkey_sha": pubkey_sha,
        "disk_size_bytes": TARGET_DISK_SIZE_BYTES,
    }

    kernel_path = boot_dir / "kernel8.img"
    initrd_path = boot_dir / "initramfs8"
    dtb_path = boot_dir / "bcm2711-rpi-4-b.dtb"
    cmdline_cache = boot_dir / "cmdline.txt"

    cache_valid = (
        base_img.is_file()
        and meta_file.is_file()
        and kernel_path.is_file()
        and initrd_path.is_file()
        and dtb_path.is_file()
        and cmdline_cache.is_file()
        and json.loads(meta_file.read_text(encoding="utf-8")) == expected_meta
    )

    if not cache_valid:
        tmp_img = base_dir / f"{stem}.img.tmp"
        tmp_img.unlink(missing_ok=True)

        if source_image.name.endswith(".img.xz"):
            print(f"[qemu_rpi4b] Decompressing {source_image.name} -> {base_img} (cached for future runs)...", flush=True)
            with tmp_img.open("wb") as out_fp:
                subprocess.run(["xz", "-dc", str(source_image)], stdout=out_fp, check=True)
        else:
            print(f"[qemu_rpi4b] Copying raw image {source_image.name} -> {base_img}...", flush=True)
            shutil.copy2(source_image, tmp_img)

        # Ensure disk size is a power of 2 (16 GiB) as required by QEMU raspi4b SD controller
        cur_size = tmp_img.stat().st_size
        target_size = TARGET_DISK_SIZE_BYTES
        while target_size < cur_size or not _is_power_of_two(target_size):
            target_size *= 2
        if cur_size != target_size:
            print(f"[qemu_rpi4b] Resizing cached base image to {target_size // (1024**3)} GiB (power-of-2 SD requirement)...", flush=True)
            subprocess.run(["qemu-img", "resize", "-f", "raw", str(tmp_img), str(target_size)], check=True)

        # Extract boot files and seed cloud-init directly into partition 1 (no sudo / no mtools)
        with Fat32BootPartition(tmp_img, writable=True) as boot_part:
            boot_part.extract_file("kernel8.img", kernel_path)
            boot_part.extract_file("initramfs8", initrd_path)
            boot_part.extract_file("bcm2711-rpi-4-b.dtb", dtb_path)
            boot_part.extract_file("cmdline.txt", cmdline_cache)

            boot_part.overwrite_existing_file("user-data", _build_cloud_init_user_data(ssh_pubkey, ssh_user))
            boot_part.overwrite_existing_file("network-config", _build_cloud_init_network_config())

        tmp_img.replace(base_img)
        meta_file.write_text(json.dumps(expected_meta, indent=2), encoding="utf-8")
        print(f"[qemu_rpi4b] Cached base image ready: {base_img}", flush=True)
    else:
        print(f"[qemu_rpi4b] Reusing cached base image: {base_img}", flush=True)

    raw_cmdline = cmdline_cache.read_text(encoding="utf-8").strip()
    m = re.search(r"(root=PARTUUID=\S+)", raw_cmdline)
    root_arg = m.group(1) if m else "root=/dev/mmcblk1p2"

    # Serial console on PL011 (ttyAMA1 on RPi 4B + Trixie 6.18), multi-user.target
    # so desktop images boot headlessly and fast:
    # - mask wayvnc (otherwise loops forever waiting for Wayland & blocks cloud-final)
    # - mask systemd-networkd-wait-online (otherwise stalls boot for 2+ min before failing)
    # - mask fstrim (avoids heavy virtual SD discard I/O during apt-get)
    # - omit `resize` here so /boot/firmware PARTUUID stays consistent; Ansible expands
    #   rootfs online once SSH is up and disables systemd's 15s hardware watchdog.
    kernel_append = (
        f"rw earlycon=pl011,mmio32,0xfe201000 console=ttyAMA1,115200 "
        f"{root_arg} rootfstype=ext4 fsck.repair=yes rootwait "
        f"systemd.unit=multi-user.target "
        f"systemd.mask=wayvnc.service systemd.mask=wayvnc-control.service "
        f"systemd.mask=systemd-networkd-wait-online.service "
        f"systemd.mask=fstrim.timer systemd.mask=fstrim.service "
        f"systemd.log_target=kmsg printk.devkmsg=on ignore_loglevel"
    )

    return PreparedImage(
        base_img=base_img,
        kernel_path=kernel_path,
        initrd_path=initrd_path,
        dtb_path=dtb_path,
        kernel_append=kernel_append,
        ssh_private_key=ssh_priv_key,
        ssh_user=ssh_user,
    )


class QemuRpi4bVm:
    """Manages a single fresh QEMU Raspberry Pi 4B run backed by a disposable ``qcow2`` overlay."""

    def __init__(
        self,
        prepared: PreparedImage,
        work_dir: Path = DEFAULT_WORK_DIR,
        ssh_port: int = 12222,
        http_port: int = 18082,
        mock_port: int | None = None,
        bind_host: str = "127.0.0.1",
        memory_mb: int = 2048,
        nic_model: str = "bcm2838-genet",
    ) -> None:
        self.prepared = prepared
        self.run_dir = work_dir / "run"
        self.ssh_port = ssh_port
        self.http_port = http_port
        self.mock_port = mock_port
        self.bind_host = bind_host
        self.memory_mb = memory_mb
        self.nic_model = nic_model
        self.overlay_path = self.run_dir / "disk.qcow2"
        self.serial_log_path = self.run_dir / "serial.log"
        self._proc: subprocess.Popen[bytes] | None = None
        self._serial_fp = None

    def _ensure_ports_available(self) -> None:
        """Fail fast if any requested host forward port is already occupied (e.g. leftover VM)."""
        ports: list[tuple[str, int]] = [
            ("SSH", self.ssh_port),
            ("HTTP", self.http_port),
        ]
        if self.mock_port is not None:
            ports.append(("HW-Mock", self.mock_port))

        busy: list[str] = []
        for label, port in ports:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind((self.bind_host, port))
                except OSError:
                    busy.append(f"{label} ({self.bind_host}:{port})")
        if busy:
            raise RuntimeError(
                f"Cannot start virtual Raspberry Pi 4B — host port(s) already in use: {', '.join(busy)}.\n"
                "Stop any previous --keep-alive QEMU VM (e.g. Ctrl+C in its terminal or "
                "`pkill -f qemu-system-aarch64`), or override ports via "
                "--ssh-port / --http-port / --mock-port."
            )

    def start(self, boot_timeout_sec: int = 420) -> None:
        """Create a fresh ``qcow2`` overlay, boot QEMU ``raspi4b``, and wait for SSH."""
        self._ensure_ports_available()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.overlay_path.unlink(missing_ok=True)

        subprocess.run(
            [
                "qemu-img",
                "create",
                "-f",
                "qcow2",
                "-F",
                "raw",
                "-b",
                str(self.prepared.base_img.resolve()),
                str(self.overlay_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        hostfwd_parts = [
            f"hostfwd=tcp:{self.bind_host}:{self.ssh_port}-:22",
            f"hostfwd=tcp:{self.bind_host}:{self.http_port}-:80",
        ]
        if self.mock_port is not None:
            hostfwd_parts.append(f"hostfwd=tcp:{self.bind_host}:{self.mock_port}-:19100")
        hostfwd = ",".join(hostfwd_parts)

        cmd = [
            "qemu-system-aarch64",
            "-M",
            "raspi4b",
            "-m",
            f"{self.memory_mb}M",
            "-kernel",
            str(self.prepared.kernel_path),
            "-initrd",
            str(self.prepared.initrd_path),
            "-dtb",
            str(self.prepared.dtb_path),
            "-append",
            self.prepared.kernel_append,
            "-drive",
            f"file={self.overlay_path},format=qcow2,if=sd",
            "-nographic",
            "-serial",
            "stdio",
            "-monitor",
            "none",
        ]

        if self.nic_model == "usb-net":
            cmd.extend(["-netdev", f"user,id=net0,{hostfwd}", "-device", "usb-net,netdev=net0"])
        else:
            cmd.extend(["-nic", f"user,model={self.nic_model},{hostfwd}"])

        mock_desc = f", HW-Mock -> {self.bind_host}:{self.mock_port}" if self.mock_port is not None else ""
        print(
            f"[qemu_rpi4b] Launching QEMU raspi4b "
            f"(SSH -> {self.bind_host}:{self.ssh_port}, HTTP -> {self.bind_host}:{self.http_port}{mock_desc})...",
            flush=True,
        )
        print(f"[qemu_rpi4b] Serial console log: {self.serial_log_path}", flush=True)

        self._serial_fp = self.serial_log_path.open("wb")
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=self._serial_fp,
            stderr=subprocess.STDOUT,
        )

        # Give QEMU a moment to fail fast on bad arguments or port conflicts before probing SSH
        time.sleep(1.0)
        self.wait_for_ssh(timeout_sec=boot_timeout_sec)

    def wait_for_ssh(self, timeout_sec: int = 420) -> None:
        """Poll SSH until the guest accepts authenticated commands."""
        deadline = time.monotonic() + timeout_sec
        last_report = 0.0
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                tail = self.read_serial_tail(60)
                raise RuntimeError(
                    f"QEMU exited prematurely with code {self._proc.returncode}.\n"
                    f"--- Last 60 lines of {self.serial_log_path} ---\n{tail}"
                )

            # Quick TCP probe before invoking ssh
            if self._tcp_open("127.0.0.1", self.ssh_port):
                try:
                    res = self.ssh_run("echo rpi-ready", check=False, timeout=20)
                    if res.returncode == 0 and "rpi-ready" in res.stdout:
                        print(f"[qemu_rpi4b] SSH ready on 127.0.0.1:{self.ssh_port}", flush=True)
                        return
                except subprocess.TimeoutExpired:
                    # sshd may accept TCP before finishing boot/key-exchange under TCG; keep polling
                    pass

            now = time.monotonic()
            if now - last_report >= 20.0:
                elapsed = int(timeout_sec - (deadline - now))
                print(f"[qemu_rpi4b] Waiting for Raspberry Pi OS boot + SSH ({elapsed}s / {timeout_sec}s)...", flush=True)
                last_report = now
            time.sleep(3)

        tail = self.read_serial_tail(80)
        raise TimeoutError(
            f"Timed out after {timeout_sec}s waiting for SSH on 127.0.0.1:{self.ssh_port}.\n"
            f"--- Last 80 lines of {self.serial_log_path} ---\n{tail}"
        )

    @staticmethod
    def _tcp_open(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    def ssh_run(
        self,
        command: str,
        check: bool = True,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        """Run a shell command on the guest over SSH using the ephemeral key."""
        ssh_cmd = [
            "ssh",
            "-i",
            str(self.prepared.ssh_private_key),
            "-p",
            str(self.ssh_port),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "BatchMode=yes",
            "-o",
            "LogLevel=ERROR",
            f"{self.prepared.ssh_user}@127.0.0.1",
            command,
        ]
        return subprocess.run(
            ssh_cmd,
            text=True,
            capture_output=True,
            check=check,
            timeout=timeout,
        )

    def read_serial_tail(self, lines: int = 60) -> str:
        if not self.serial_log_path.is_file():
            return "(no serial log)"
        content = [
            line
            for line in self.serial_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if "Slirp: Failed to send packet" not in line
        ]
        return "\n".join(content[-lines:])

    def stop(self) -> None:
        """Gracefully power off the guest and terminate the QEMU process."""
        if self._proc is None:
            return
        if self._proc.poll() is None:
            print("[qemu_rpi4b] Shutting down virtual Raspberry Pi 4B...", flush=True)
            try:
                self.ssh_run("sudo poweroff", check=False, timeout=15)
                self._proc.wait(timeout=45)
            except Exception:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5)
        self._proc = None
        if self._serial_fp is not None:
            try:
                self._serial_fp.close()
            finally:
                self._serial_fp = None
