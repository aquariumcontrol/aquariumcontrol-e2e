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

"""Pure-Python MBR + FAT32 helper for Raspberry Pi OS boot partitions.

Works identically on macOS and Linux without requiring ``sudo``, ``mount``, or
``mtools``. Supports:

* Locating the FAT32 boot partition (partition 1) from an MBR disk image.
* Extracting boot artifacts (``kernel8.img``, ``initramfs8``,
  ``bcm2711-rpi-4-b.dtb``, ``cmdline.txt``).
* Overwriting existing root-directory files (such as Raspberry Pi OS Trixie's
  ``user-data`` and ``network-config`` cloud-init files) cleanly in place by
  following their allocated FAT32 cluster chain and updating the directory
  entry size.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


@dataclass(frozen=True)
class Fat32Entry:
    name: str
    first_cluster: int
    size: int
    is_dir: bool
    dir_entry_file_offset: int  # Absolute byte offset of the 32-byte SFN dir entry in the disk image


class Fat32BootPartition:
    """Read and in-place patch files in partition 1 (FAT32) of a raw disk image."""

    def __init__(self, image_path: Path, writable: bool = False) -> None:
        self.image_path = image_path
        self.writable = writable
        self._fp: BinaryIO = image_path.open("r+b" if writable else "rb")

        # Parse MBR partition table (partition 1)
        self._fp.seek(0)
        mbr = self._fp.read(512)
        if len(mbr) < 512 or mbr[510:512] != b"\x55\xaa":
            raise ValueError(f"{image_path}: invalid MBR boot signature")

        boot_part_offset = None
        for idx in range(4):
            entry = mbr[446 + idx * 16 : 446 + (idx + 1) * 16]
            ptype = entry[4]
            start_lba = struct.unpack_from("<I", entry, 8)[0]
            if ptype in (0x0B, 0x0C, 0x0E):
                boot_part_offset = start_lba * 512
                break
        if boot_part_offset is None:
            raise ValueError(f"{image_path}: no FAT32 boot partition found in MBR")

        self.part_offset = boot_part_offset

        # Parse FAT32 BIOS Parameter Block (BPB)
        self._fp.seek(self.part_offset)
        bpb = self._fp.read(90)
        self.bytes_per_sector, self.sectors_per_cluster, self.reserved_sectors, self.num_fats = (
            struct.unpack_from("<HBHB", bpb, 11)
        )
        self.sectors_per_fat = struct.unpack_from("<I", bpb, 36)[0]
        self.root_cluster = struct.unpack_from("<I", bpb, 44)[0]

        if self.bytes_per_sector == 0 or self.sectors_per_cluster == 0 or self.sectors_per_fat == 0:
            raise ValueError(f"{image_path}: partition 1 does not look like a valid FAT32 volume")

        self.fat_offset = self.part_offset + self.reserved_sectors * self.bytes_per_sector
        self.data_offset = (
            self.part_offset
            + (self.reserved_sectors + self.num_fats * self.sectors_per_fat) * self.bytes_per_sector
        )
        self.cluster_size = self.sectors_per_cluster * self.bytes_per_sector

        # Load FAT1 into memory (typically ~4 MB for a 512 MB boot partition)
        self._fp.seek(self.fat_offset)
        self._fat_bytes = self._fp.read(self.sectors_per_fat * self.bytes_per_sector)

    def close(self) -> None:
        self._fp.close()

    def __enter__(self) -> "Fat32BootPartition":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _next_cluster(self, cluster: int) -> int | None:
        entry_off = cluster * 4
        if entry_off + 4 > len(self._fat_bytes):
            return None
        val = struct.unpack_from("<I", self._fat_bytes, entry_off)[0] & 0x0FFFFFFF
        if val == 0 or val >= 0x0FFFFFF8:
            return None
        return val

    def _cluster_chain(self, start_cluster: int) -> list[int]:
        chain: list[int] = []
        seen: set[int] = set()
        cur: int | None = start_cluster
        while cur is not None and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            cur = self._next_cluster(cur)
        return chain

    def _cluster_file_offset(self, cluster: int) -> int:
        return self.data_offset + (cluster - 2) * self.cluster_size

    def list_root(self) -> dict[str, Fat32Entry]:
        """Return a mapping of filename -> Fat32Entry for the boot partition root."""
        entries: dict[str, Fat32Entry] = {}
        lfn_parts: list[str] = []

        for clus in self._cluster_chain(self.root_cluster):
            clus_off = self._cluster_file_offset(clus)
            self._fp.seek(clus_off)
            raw = self._fp.read(self.cluster_size)

            for pos in range(0, len(raw), 32):
                ent = raw[pos : pos + 32]
                if len(ent) < 32 or ent[0] == 0x00:
                    return entries
                if ent[0] == 0xE5:
                    lfn_parts.clear()
                    continue
                attr = ent[11]
                if attr == 0x0F:
                    # Long File Name (LFN) entry
                    chunk = ent[1:11] + ent[14:26] + ent[28:32]
                    decoded = chunk.decode("utf-16le", errors="ignore")
                    decoded = decoded.split("\x00", 1)[0]
                    lfn_parts.insert(0, decoded)
                    continue
                if attr & 0x08:
                    # Volume label
                    lfn_parts.clear()
                    continue

                if lfn_parts:
                    name = "".join(lfn_parts)
                    lfn_parts.clear()
                else:
                    stem = ent[0:8].decode("ascii", errors="ignore").rstrip()
                    ext = ent[8:11].decode("ascii", errors="ignore").rstrip()
                    name = f"{stem}.{ext}" if ext else stem

                clus_hi = struct.unpack_from("<H", ent, 20)[0]
                clus_lo = struct.unpack_from("<H", ent, 26)[0]
                first_clus = (clus_hi << 16) | clus_lo
                size = struct.unpack_from("<I", ent, 28)[0]
                is_dir = bool(attr & 0x10)
                entries[name] = Fat32Entry(
                    name=name,
                    first_cluster=first_clus,
                    size=size,
                    is_dir=is_dir,
                    dir_entry_file_offset=clus_off + pos,
                )

        return entries

    def read_file(self, filename: str) -> bytes:
        """Read a file from the root directory of the boot partition."""
        entries = self.list_root()
        if filename not in entries:
            raise FileNotFoundError(f"{filename!r} not found in boot partition of {self.image_path}")
        entry = entries[filename]
        if entry.is_dir:
            raise IsADirectoryError(f"{filename!r} is a directory")

        out = bytearray()
        remaining = entry.size
        for clus in self._cluster_chain(entry.first_cluster):
            if remaining <= 0:
                break
            self._fp.seek(self._cluster_file_offset(clus))
            chunk = self._fp.read(min(self.cluster_size, remaining))
            out.extend(chunk)
            remaining -= len(chunk)
        return bytes(out)

    def extract_file(self, filename: str, dest: Path) -> Path:
        """Extract a file from the boot partition root to ``dest``."""
        data = self.read_file(filename)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return dest

    def overwrite_existing_file(self, filename: str, new_content: bytes) -> None:
        """Overwrite an existing root-directory file within its allocated cluster capacity.

        Because Raspberry Pi OS Trixie pre-creates ``user-data`` (~3.2 KB) and
        ``network-config`` (~1.7 KB), overwriting them within their already-allocated
        clusters updates only the data clusters and the 4-byte directory file size —
        requiring no FAT cluster allocation and preserving filesystem integrity.
        """
        if not self.writable:
            raise PermissionError("Fat32BootPartition opened read-only")

        entries = self.list_root()
        if filename not in entries:
            raise FileNotFoundError(
                f"{filename!r} does not exist in boot partition of {self.image_path}. "
                "This helper requires Raspberry Pi OS Trixie (cloud-init enabled)."
            )
        entry = entries[filename]
        chain = self._cluster_chain(entry.first_cluster)
        capacity = len(chain) * self.cluster_size
        if len(new_content) > capacity:
            raise ValueError(
                f"Content for {filename!r} ({len(new_content)} bytes) exceeds allocated "
                f"cluster capacity ({capacity} bytes)."
            )

        offset = 0
        for clus in chain:
            self._fp.seek(self._cluster_file_offset(clus))
            chunk = new_content[offset : offset + self.cluster_size]
            if len(chunk) < self.cluster_size:
                chunk = chunk + b"\x00" * (self.cluster_size - len(chunk))
            self._fp.write(chunk)
            offset += self.cluster_size

        # Update the 4-byte file size field at offset +28 inside the SFN directory entry
        self._fp.seek(entry.dir_entry_file_offset + 28)
        self._fp.write(struct.pack("<I", len(new_content)))
        self._fp.flush()
