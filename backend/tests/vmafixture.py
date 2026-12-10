"""Build small VMA archives for tests, from the same format description the reader uses.

Not a general writer: enough to put chosen bytes at chosen offsets of chosen
disks, with configs, so the reader and everything above it can be tested on the
shape a node actually produces (zero blocks left out, clusters out of order).
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

BLOCK = 4096
CLUSTER = 16 * BLOCK
UUID = bytes(range(16))


def _md5_into(buf: bytearray, at: int) -> None:
    buf[at:at + 16] = b"\0" * 16
    buf[at:at + 16] = hashlib.md5(bytes(buf)).digest()


def build(disks: Dict[str, Tuple[int, Dict[int, bytes]]], configs: Dict[str, bytes],
          *, uuid: bytes = UUID, per_extent: int = 59) -> bytes:
    """``disks``: name -> (size, {offset: data}); data is placed at 4 KiB granularity."""
    blobs = bytearray(b"\0")  # offset 0 means "none", so the buffer starts with a pad byte

    def blob(data: bytes) -> int:
        at = len(blobs)
        blobs.extend(len(data).to_bytes(2, "little") + data)
        return at

    names = [(blob(n.encode() + b"\0"), blob(d)) for n, d in configs.items()]
    devs = [(blob(name.encode() + b"\0"), size) for name, (size, _) in disks.items()]
    header_size = 12288 + ((len(blobs) + 511) // 512) * 512
    header = bytearray(header_size)
    header[0:4] = b"VMA\0"
    header[4:8] = (1).to_bytes(4, "big")
    header[8:24] = uuid
    header[24:32] = (1790000000).to_bytes(8, "big")
    header[48:52] = (12288).to_bytes(4, "big")
    header[52:56] = (header_size - 12288).to_bytes(4, "big")
    header[56:60] = header_size.to_bytes(4, "big")
    for i, (n, d) in enumerate(names):
        header[2044 + 4 * i:2048 + 4 * i] = n.to_bytes(4, "big")
        header[3068 + 4 * i:3072 + 4 * i] = d.to_bytes(4, "big")
    for dev_id, (n, size) in enumerate(devs, start=1):
        at = 4096 + 32 * dev_id
        header[at:at + 4] = n.to_bytes(4, "big")
        header[at + 8:at + 16] = size.to_bytes(8, "big")
    header[12288:12288 + len(blobs)] = blobs
    _md5_into(header, 32)

    # Every cluster of every disk is sent, the way vzdump does: a cluster with
    # no data blocks still gets a blockinfo with an empty mask.
    infos: List[Tuple[int, int, int, List[bytes]]] = []
    for dev_id, (name, (size, data)) in enumerate(disks.items(), start=1):
        blocks: Dict[int, bytes] = {}
        for offset, chunk in data.items():
            for i in range(0, len(chunk), BLOCK):
                piece = chunk[i:i + BLOCK]
                blocks[(offset + i) // BLOCK] = piece.ljust(BLOCK, b"\0")
        for cluster in range((size + CLUSTER - 1) // CLUSTER):
            mask, payload = 0, []
            for bit in range(16):
                block = cluster * 16 + bit
                if block in blocks and blocks[block].count(0) != BLOCK:
                    mask |= 1 << bit
                    payload.append(blocks[block])
            infos.append((dev_id, cluster, mask, payload))
    out = bytearray(header)
    for start in range(0, len(infos), per_extent):
        chunk = infos[start:start + per_extent]
        head = bytearray(512)
        head[0:4] = b"VMAE"
        count = sum(len(p) for *_, p in chunk)
        head[6:8] = count.to_bytes(2, "big")
        head[8:24] = uuid
        for i, (dev_id, cluster, mask, _p) in enumerate(chunk):
            info = (mask << 48) | (dev_id << 32) | cluster
            head[40 + 8 * i:48 + 8 * i] = info.to_bytes(8, "big")
        _md5_into(head, 24)
        out += head
        for *_rest, payload in chunk:
            for block in payload:
                out += block
    return bytes(out)


CONFIG = (b"agent: 1\nbios: ovmf\nboot: order=scsi0;ide2;net0\ncores: 1\nmemory: 2048\n"
          b"efidisk0: local-lvm:vm-10000-disk-2,efitype=4m,size=4M\n"
          b"ide2: none,media=cdrom\nname: native-proxmox\n"
          b"net0: virtio=BC:24:11:17:C3:86,bridge=vmbr0\nostype: l26\n"
          b"scsi0: local-lvm:vm-10000-disk-0,iothread=1,size=32G\nscsihw: virtio-scsi-single\n"
          b"smbios1: uuid=65176acf-4879-4e6b-9793-1f746ecc990d\nsockets: 2\n"
          b"vmgenid: 54798546-686a-4981-a1a9-f0560b52f431\n")


def guest(seed: bytes = b"A") -> bytes:
    """A two-disk guest like VM 10000: a small EFI disk and a sparse system disk."""
    return build(
        {"drive-efidisk0": (540672, {0: seed * 8192}),
         "drive-scsi0": (4 * 1024 * 1024, {0: b"boot" * 1024, 3 * CLUSTER + BLOCK: seed * 5000})},
        {"qemu-server.conf": CONFIG},
    )


def write_archive(path: Path, data: bytes) -> Path:
    """``data`` as ``path`` (a ``.vma.zst`` is compressed with the real zstd)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".zst":
        path.write_bytes(subprocess.run(["zstd", "-q", "-c"], input=data, check=True,
                                        stdout=subprocess.PIPE).stdout)
    else:
        path.write_bytes(data)
    return path
