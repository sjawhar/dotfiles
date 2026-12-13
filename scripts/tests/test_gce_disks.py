#!/usr/bin/env python3
"""Tests for devbox/gce-disks' local-SSD scratch: scratch_array and mount_scratch.

For an inactive array, scratch_array probes each SSD with libblkid (disk_type) before mdadm
creates or assembles it. Creation requires blank SSDs. Assembly requires every SSD to be a RAID
member with the same array UUID. Other SSD signatures or probe failures stop before either
mdadm action.

mount_scratch then probes the array. It keeps existing XFS and makes XFS only when the probe
finds no signature. Other array signatures or probe failures stop before mkfs.xfs or ensure_mount,
possibly after mdadm --assemble.

Refusals cover unexpected file systems, bad superblock checksums, partition tables, conflicting
signatures, devices of no size or missing devices. Inactive SSD admission also refuses RAID
superblocks that mdadm --examine cannot read or that give no array UUID.

Each test sources the real script up to the first line of its root-only main part and runs
mount_scratch, so the script's own scratch_array and disk_type decide, and the test host's python3
and libblkid probe 2 MiB image files in place of the SSDs and of the array. In place of the
hardware: settle_ssds prints the SSD images' paths, `readlink -f /dev/md/scratch` prints the array
image's path, and the SSDs' names are none that /sys/class/block holds, so no SSD is in an active
array. mdadm, mkfs.xfs, mount and ensure_mount (the mount on /mnt/scratch) are stand-ins that log
each call and write nothing. mdadm --examine --export prints the output a test gave for an SSD,
and fails as mdadm does on a device with no md superblock otherwise. No test needs root, a loop
device, systemd or the network.
"""

from __future__ import annotations

import os
import struct
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import final

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "devbox" / "gce-disks"
# The first line of the script's main part, which needs root and acts on the machine's disks. The
# tests source every line before it, which sets constants and defines functions only.
MAIN = '((EUID == 0)) || die "run as root (devbox/gce-disks.service)"\n'
# The size of each image. On a device of up to 1,440 KiB libblkid takes the first signature it
# finds and looks for no second one (blkid_probe_is_tiny), so a smaller image would not show
# conflicting signatures.
DISK_BYTES = 2 << 20
# The local SSDs' kernel names: none that /sys/class/block holds.
SSD_NAMES = ("gce-disks-test-ssd0", "gce-disks-test-ssd1")
ARRAY_UUID = "4c1e6a2b:9f0d3e57:a1b2c3d4:e5f60718"
OTHER_UUID = "0badc0de:0badc0de:0badc0de:0badc0de"

# mdadm logs each call. --examine prints examine/<the device's name> when the test wrote one, and
# otherwise fails as mdadm does on a device with no md superblock. Every other call writes nothing.
FAKE_MDADM = """#!/bin/sh
echo "mdadm $*" >>"$FAKE_DIR/calls"
if [ "$1" = --examine ]; then
    for dev; do :; done
    if [ -e "$FAKE_DIR/examine/${dev##*/}" ]; then
        exec cat "$FAKE_DIR/examine/${dev##*/}"
    fi
    echo "mdadm: No md superblock detected on $dev." >&2
    exit 1
fi
"""
# mkfs.xfs and mount log each call and write nothing.
FAKE_WRITER = """#!/bin/sh
echo "${0##*/} $*" >>"$FAKE_DIR/calls"
"""
# The script's functions, then mount_scratch, with the SSD images as the settled local SSDs, the
# array image as /dev/md/scratch, and a logged call in place of the mount on /mnt/scratch.
HARNESS = r"""
source "$GCE_DISKS_FUNCTIONS"
settle_ssds() { printf '%s\n' "$TEST_SSDS"; }
readlink() {
    if [[ "$*" == "-f /dev/md/scratch" ]]; then
        printf '%s\n' "$TEST_MD"
    else
        command readlink "$@"
    fi
}
ensure_mount() { echo "ensure_mount $*" >>"$FAKE_DIR/calls"; }
mount_scratch
"""

# A signature: its offset on the disk, and its bytes.
Signature = tuple[int, bytes]


def xfs() -> Signature:
    """The superblock of a version 4 XFS file system of DISK_BYTES. libblkid checks its geometry
    against itself (xfs_verify_sb), and a checksum only from version 5."""
    sb = bytearray(512)
    sb[0:4] = b"XFSB"
    struct.pack_into(">IQ", sb, 4, 4096, DISK_BYTES // 4096)  # block size, data blocks
    # Realtime extent size in blocks, blocks of an allocation group, allocation groups.
    struct.pack_into(">III", sb, 80, 1, DISK_BYTES // 4096, 1)
    struct.pack_into(">HHHH", sb, 100, 4, 512, 512, 8)  # version, sector, inode size, inodes a block
    # The base-2 logarithms of the block size, sector size, inode size, inodes of a block and blocks
    # of an allocation group; then no realtime extents, no mkfs in progress, and at most 25 percent
    # of the space for inodes.
    sb[120:128] = bytes([12, 9, 9, 3, 9, 0, 0, 25])
    return 0, bytes(sb)


def ext4(metadata_csum: bool = False) -> Signature:
    """An ext4 superblock 1 KiB into the disk: the ext magic and the extents feature, by which
    libblkid tells ext4 from ext2 and ext3. With metadata_csum the superblock requires a checksum,
    which stays zero, so its checksum is bad."""
    sb = bytearray(1024)
    struct.pack_into("<H", sb, 0x38, 0xEF53)
    struct.pack_into("<I", sb, 0x60, 0x40)
    if metadata_csum:
        struct.pack_into("<I", sb, 0x64, 0x400)
    return 1024, bytes(sb)


def raid_member() -> Signature:
    """A version 0.90 md superblock, which libblkid finds 64 KiB before the disk's end."""
    sb = bytearray(64)
    struct.pack_into("<I", sb, 0, 0xA92B4EFC)  # md magic
    struct.pack_into("<I", sb, 8, 90)  # minor version
    struct.pack_into("<I", sb, 20, 1)  # first word of the UUID
    struct.pack_into("<I", sb, 32, 1024)  # used KiB
    return DISK_BYTES - (64 << 10), bytes(sb)


def raid_member_bad_csum() -> Signature:
    """A version 1.2 md superblock 4 KiB into the disk whose checksum is wrong, so libblkid with
    BADCSUM reports both TYPE=linux_raid_member and SBBADCSUM=1."""
    sb = bytearray(256)
    struct.pack_into("<I", sb, 0, 0xA92B4EFC)  # md magic
    struct.pack_into("<I", sb, 4, 1)  # major version
    struct.pack_into("<I", sb, 92, 2)  # raid_disks
    struct.pack_into("<Q", sb, 144, 8)  # super_offset: 8 sectors (4 KiB)
    struct.pack_into("<I", sb, 216, 0)  # sb_csum: wrong checksum
    return 4096, bytes(sb)


def partition_table() -> Signature:
    """A DOS partition table with one Linux partition on the disk's second MiB."""
    mbr = bytearray(512)
    mbr[446 + 4] = 0x83  # Linux partition type
    struct.pack_into("<II", mbr, 446 + 8, 2048, 2048)  # first sector, sectors
    mbr[510:512] = b"\x55\xaa"
    return 0, bytes(mbr)


@final
@dataclass(frozen=True)
class Run:
    status: int
    stderr: str
    writes: list[str]  # each stand-in call but mdadm --examine, in order, as its name and arguments
    changed: list[str]  # the name of each image the run changed, made or removed


@final
class Box:
    """A temporary directory with the script's functions, the stand-ins, and the paths of two local
    SSDs (ssds) and of the array (md). A test makes the images it needs at those paths."""

    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        lines = SCRIPT.read_text().splitlines(keepends=True)
        test.assertEqual(lines.count(MAIN), 1, f"{SCRIPT} holds {MAIN.strip()!r} {lines.count(MAIN)} times, want once")
        functions = self.dir / "gce-disks-functions"
        _ = functions.write_text("".join(lines[: lines.index(MAIN)]))
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, text in (("mdadm", FAKE_MDADM), ("mkfs.xfs", FAKE_WRITER), ("mount", FAKE_WRITER)):
            _ = (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        (self.dir / "examine").mkdir()
        self.ssds = [self.dir / name for name in SSD_NAMES]
        for ssd in self.ssds:
            test.assertFalse(Path("/sys/class/block", ssd.name).exists(), f"this host has a block device {ssd.name}")
        self.md = self.dir / "md127"
        self.env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            FAKE_DIR=str(self.dir),
            GCE_DISKS_FUNCTIONS=str(functions),
            TEST_SSDS="\n".join(map(str, self.ssds)),
            TEST_MD=str(self.md),
        )

    def image(self, path: Path, *sigs: Signature) -> None:
        """Writes a disk image of DISK_BYTES at path, with zero bytes but for sigs."""
        image = bytearray(DISK_BYTES)
        for at, data in sigs:
            image[at : at + len(data)] = data
        _ = path.write_bytes(bytes(image))

    def examine(self, ssd: Path, uuid: str | None) -> None:
        """Gives ssd the output of mdadm --examine --export for a RAID 0 member of two; with no
        array UUID when uuid is None."""
        lines = ["MD_LEVEL=raid0", "MD_DEVICES=2", "MD_NAME=sami-devbox:scratch"]
        if uuid is not None:
            lines.append(f"MD_UUID={uuid}")
        lines.append("MD_DEV_UUID=11111111:22222222:33333333:44444444")
        _ = (self.dir / "examine" / ssd.name).write_text("".join(f"{line}\n" for line in lines))

    def raid_members(self) -> None:
        """Makes both SSDs members of one array, as a reboot finds them."""
        for ssd in self.ssds:
            self.image(ssd, raid_member())
            self.examine(ssd, ARRAY_UUID)

    def images(self) -> dict[str, bytes | None]:
        return {path.name: path.read_bytes() if path.exists() else None for path in (*self.ssds, self.md)}

    def run(self) -> Run:
        before = self.images()
        out = subprocess.run(["bash", "-c", HARNESS], env=self.env, capture_output=True, text=True, timeout=60)
        after = self.images()
        log = self.dir / "calls"
        calls = log.read_text().splitlines() if log.exists() else []
        return Run(
            status=out.returncode,
            stderr=out.stderr,
            writes=[call for call in calls if not call.startswith("mdadm --examine ")],
            changed=[name for name in before if before[name] != after[name]],
        )

    def create(self) -> str:
        ssd0, ssd1 = self.ssds
        return f"mdadm --create /dev/md/scratch --name=scratch --level=0 --raid-devices=2 --run {ssd0} {ssd1}"

    def assemble(self) -> str:
        ssd0, ssd1 = self.ssds
        return f"mdadm --assemble /dev/md/scratch --run {ssd0} {ssd1}"

    def mkfs(self) -> str:
        return f"mkfs.xfs -q -K -L scratch {self.md}"

    def mount(self) -> str:
        return f"ensure_mount {self.md} /mnt/scratch noatime"


class ScratchCase(unittest.TestCase):
    def box(self) -> Box:
        return Box(self)

    def assert_ran(self, run: Run, writes: list[str]) -> None:
        self.assertEqual(run.status, 0, run.stderr)
        self.assertEqual(run.writes, writes, run.stderr)
        self.assertEqual(run.changed, [], run.stderr)

    def assert_refused(self, run: Run, writes: list[str]) -> None:
        """The step stopped (die's status 1) after writes alone, and every image keeps its bytes."""
        self.assertEqual(run.status, 1, run.stderr)
        self.assertEqual(run.writes, writes, run.stderr)
        self.assertEqual(run.changed, [], run.stderr)


class ScratchArrayTest(ScratchCase):
    """What scratch_array does with the local SSDs it finds."""

    def test_blank_ssds_get_a_new_array_and_xfs(self) -> None:
        box = self.box()
        for ssd in box.ssds:
            box.image(ssd)
        box.image(box.md)
        self.assert_ran(box.run(), [box.create(), box.mkfs(), box.mount()])

    def test_members_of_one_array_are_assembled_and_its_xfs_is_kept(self) -> None:
        box = self.box()
        box.raid_members()
        box.image(box.md, xfs())
        self.assert_ran(box.run(), [box.assemble(), box.mount()])

    def refused_beside_a_blank_ssd(self, *sigs: Signature) -> None:
        box = self.box()
        box.image(box.ssds[0])
        box.image(box.ssds[1], *sigs)
        box.image(box.md)
        self.assert_refused(box.run(), [])

    def test_an_ssd_with_another_file_system_is_refused(self) -> None:
        self.refused_beside_a_blank_ssd(ext4())

    def test_an_ssd_with_a_bad_ext4_superblock_checksum_is_refused(self) -> None:
        self.refused_beside_a_blank_ssd(ext4(metadata_csum=True))

    def test_an_ssd_with_a_partition_table_is_refused(self) -> None:
        self.refused_beside_a_blank_ssd(partition_table())

    def test_an_ssd_with_conflicting_signatures_is_refused(self) -> None:
        self.refused_beside_a_blank_ssd(xfs(), ext4())

    def test_an_ssd_that_cannot_be_opened_is_refused(self) -> None:
        box = self.box()
        box.image(box.ssds[0])
        box.image(box.md)
        self.assert_refused(box.run(), [])

    def test_an_ssd_of_no_size_is_refused(self) -> None:
        box = self.box()
        box.image(box.ssds[0])
        _ = box.ssds[1].write_bytes(b"")
        box.image(box.md)
        self.assert_refused(box.run(), [])

    def test_raid_members_that_mdadm_cannot_examine_are_refused(self) -> None:
        box = self.box()
        for ssd in box.ssds:
            box.image(ssd, raid_member())
        box.image(box.md)
        self.assert_refused(box.run(), [])

    def test_raid_members_without_an_array_uuid_are_refused(self) -> None:
        box = self.box()
        for ssd in box.ssds:
            box.image(ssd, raid_member())
            box.examine(ssd, None)
        box.image(box.md)
        self.assert_refused(box.run(), [])

    def test_members_of_different_arrays_are_refused(self) -> None:
        box = self.box()
        box.raid_members()
        box.examine(box.ssds[1], OTHER_UUID)
        box.image(box.md, xfs())
        self.assert_refused(box.run(), [])

    def test_a_blank_ssd_beside_a_raid_member_is_refused(self) -> None:
        box = self.box()
        box.image(box.ssds[0])
        box.image(box.ssds[1], raid_member())
        box.examine(box.ssds[1], ARRAY_UUID)
        box.image(box.md, xfs())
        self.assert_refused(box.run(), [])

    def test_raid_members_with_a_bad_superblock_checksum_are_refused(self) -> None:
        box = self.box()
        for ssd in box.ssds:
            box.image(ssd, raid_member_bad_csum())
            box.examine(ssd, ARRAY_UUID)
        box.image(box.md, xfs())
        self.assert_refused(box.run(), [])


class MountScratchTest(ScratchCase):
    """What mount_scratch does with the array that scratch_array assembled from its members."""

    def refused_array(self, *sigs: Signature) -> None:
        box = self.box()
        box.raid_members()
        box.image(box.md, *sigs)
        self.assert_refused(box.run(), [box.assemble()])

    def test_an_array_with_another_file_system_is_refused(self) -> None:
        self.refused_array(ext4())

    def test_an_array_with_a_bad_ext4_superblock_checksum_is_refused(self) -> None:
        self.refused_array(ext4(metadata_csum=True))

    def test_an_array_with_a_partition_table_is_refused(self) -> None:
        self.refused_array(partition_table())

    def test_an_array_with_conflicting_signatures_is_refused(self) -> None:
        self.refused_array(xfs(), ext4())

    def test_an_array_device_that_cannot_be_opened_is_refused(self) -> None:
        box = self.box()
        box.raid_members()
        self.assert_refused(box.run(), [box.assemble()])

    def test_an_array_of_no_size_is_refused(self) -> None:
        box = self.box()
        box.raid_members()
        _ = box.md.write_bytes(b"")
        self.assert_refused(box.run(), [box.assemble()])


if __name__ == "__main__":
    _ = unittest.main()
