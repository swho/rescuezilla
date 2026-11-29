# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-11-29 (Community Fork): SeekZilla v2.3 unified Backup-Set
#   folder tests (backup_set.py, ImageFolderQuery snapshots, BackupManager
#   `<base>/snapshots/<snap>` guard) (GPL-3.0-or-later).
# ----------------------------------------------------------------------
#   This program is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation, either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.
# ----------------------------------------------------------------------
import collections
import datetime
import io
import json
import os
import random
import shutil
import stat
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from unittest import mock

import backup_manager
import backup_set as bs
import block_hash as bh
import diff_format as df
import diff_synthesizer as ds
from backup_manager import BackupManager
from utility import Utility

GIB = 1024**3


# ----------------------------------------------------------------------
# Fake backup folder builders
# ----------------------------------------------------------------------


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _ts(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi).timestamp()


def _write_valid_bhash(path, fs=b"ntfs"):
    bh.write_bhash_file(
        path,
        bh.BlockHashIndex(
            chunk_size=1048576,
            block_size=4096,
            totalblock=256,
            device_size=256 * 4096,
            num_chunks=1,
            fs_name=fs,
            digests=b"\x11" * 32,
        ),
    )


def _blkdev_text(rows):
    """`lsblk -oKNAME,NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL` style text."""
    hdr = "KNAME     NAME        SIZE TYPE FSTYPE MOUNTPOINT MODEL"
    out = [hdr]
    model_col = hdr.index("MODEL")
    for kname, size, model in rows:
        left = "{k:<9} {n:<10} {s:>5} disk".format(k=kname, n=kname, s=size)
        out.append(left.ljust(model_col) + model)
    return "\n".join(out) + "\n"


def make_full_point(
    path,
    disk="sda",
    parts=("sda1", "sda2"),
    bhash=True,
    images=True,
    blkid_lines=None,
    blkdev_rows=None,
    parted_model=None,
    parts_mtime=None,
    extra_disks=(),
    img_id=True,
):
    """Minimal Rescuezilla/SeekZilla full backup folder (metadata + fake images).

    `img_id` writes Info-img-id.txt, the completion marker SeekZilla writes
    after a fully successful backup (required for points inside snapshots/).
    """
    os.makedirs(path, exist_ok=True)
    disks = [disk] + list(extra_disks)
    _write(os.path.join(path, "disk"), " ".join(disks) + "\n")
    _write(os.path.join(path, "parts"), " ".join(parts) + "\n")
    _write(os.path.join(path, "clonezilla-img"), "log\n")
    if img_id:
        _write(os.path.join(path, bs.INFO_IMG_ID_FILENAME), "IMG_ID=test\n")
    if images:
        for p in parts:
            with open(os.path.join(path, p + ".ntfs-ptcl-img.zst.aa"), "wb") as fh:
                fh.write(b"\x28\xb5\x2f\xfd" + b"\x00" * 60)
            if bhash:
                _write_valid_bhash(os.path.join(path, bh.bhash_index_filename(p)))
    if blkid_lines is not None:
        _write(os.path.join(path, "blkid.list"), "\n".join(blkid_lines) + "\n")
    if blkdev_rows is not None:
        _write(os.path.join(path, "blkdev.list"), _blkdev_text(blkdev_rows))
    if parted_model is not None:
        for d in disks:
            _write(
                os.path.join(path, d + "-pt.parted"),
                "Model: " + parted_model + "\nDisk /dev/" + d + ": 16777216s\n",
            )
    if parts_mtime is not None:
        os.utime(os.path.join(path, "parts"), (parts_mtime, parts_mtime))
    return path


def make_diff_point(path, base_rel, suggested, disk="sda", parts=("sda1", "sda2"), img_id=True):
    """Minimal differential point: metadata + Info-rzdiff-manifest.json."""
    os.makedirs(path, exist_ok=True)
    _write(os.path.join(path, "disk"), disk + "\n")
    _write(os.path.join(path, "parts"), " ".join(parts) + "\n")
    if img_id:
        _write(os.path.join(path, bs.INFO_IMG_ID_FILENAME), "IMG_ID=test\n")
    manifest = df.make_manifest(
        base_relative_path=base_rel, base_suggested_dir_name=suggested, partitions={}
    )
    _write(os.path.join(path, df.DIFF_MANIFEST_FILENAME), json.dumps(manifest))
    return path


def make_standard_set(parent, name="PC1-Win11-sda", **kw):
    """Root (Initial Full, 2026-11-20 10:00) + 4 snapshots, as in the handoff §2."""
    root = make_full_point(
        os.path.join(parent, name), parts_mtime=_ts(2026, 11, 20, 10, 0), **kw
    )
    snaps = os.path.join(root, "snapshots")
    make_diff_point(os.path.join(snaps, "2026-11-25-1830-diff"), "../..", name)
    make_diff_point(os.path.join(snaps, "2026-11-28-2100-diff"), "../..", name)
    make_full_point(os.path.join(snaps, "2026-12-01-0900-full"))
    make_diff_point(
        os.path.join(snaps, "2026-12-05-1400-diff"),
        "../2026-12-01-0900-full",
        "2026-12-01-0900-full",
    )
    return root


def blkid_line(dev, uuid=None, partuuid=None, fstype="ntfs"):
    s = "/dev/" + dev + ":"
    if uuid:
        s += ' UUID="' + uuid + '"'
    s += ' TYPE="' + fstype + '"'
    if partuuid:
        s += ' PARTUUID="' + partuuid + '"'
    return s


def live_drive(capacity, model, uuids_by_part):
    return {
        "capacity": capacity,
        "model": model,
        "partitions": collections.OrderedDict(
            ("/dev/" + p, {"uuid": u}) for p, u in uuids_by_part.items()
        ),
    }


class _TmpDirMixin:
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._td.name)

    def tearDown(self):
        self._td.cleanup()


# ----------------------------------------------------------------------
# 1. snapshots/ scan, timeline order, latest Full base, relative_path
# ----------------------------------------------------------------------


class BackupSetTimelineTest(_TmpDirMixin, unittest.TestCase):
    def test_timeline_sorted_newest_first_and_latest_full_is_snapshot_full(self):
        root = make_standard_set(self.root)
        info = bs.inspect_backup_set(root)
        self.assertIsNotNone(info)
        self.assertEqual(
            [p["name"] for p in info["timeline"]],
            [
                "2026-12-05-1400-diff",
                "2026-12-01-0900-full",
                "2026-11-28-2100-diff",
                "2026-11-25-1830-diff",
                "PC1-Win11-sda",
            ],
        )
        self.assertEqual(
            [p["kind"] for p in info["timeline"]], ["diff", "full", "diff", "diff", "full"]
        )
        self.assertEqual(info["snapshot_count"], 5)
        self.assertEqual(info["full_count"], 2)
        self.assertEqual(info["diff_count"], 3)
        self.assertTrue(info["timeline"][-1]["is_root"])
        self.assertEqual(info["latest_full_name"], "2026-12-01-0900-full")
        self.assertFalse(info["latest_full_is_root"])
        self.assertEqual(
            info["latest_full_dir"], os.path.join(root, "snapshots", "2026-12-01-0900-full")
        )
        self.assertEqual(info["latest_activity_display"], "2026-12-05 14:00")
        by_name = {p["name"]: p for p in info["timeline"]}
        self.assertEqual(by_name["2026-12-05-1400-diff"]["base_label"], "2026-12-01 09:00 Full")
        self.assertEqual(
            by_name["2026-11-25-1830-diff"]["base_label"], "Initial Full (2026-11-20 10:00)"
        )
        self.assertFalse(by_name["2026-11-25-1830-diff"]["base_missing"])
        self.assertEqual(by_name["2026-12-01-0900-full"]["base_label"], "Standalone Full")

    def test_root_only_set_uses_root_as_latest_full(self):
        root = make_full_point(os.path.join(self.root, "2026-11-27-1606-img-seekzilla"))
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["snapshot_count"], 1)
        self.assertTrue(info["latest_full_is_root"])
        self.assertEqual(info["latest_full_dir"], root)
        self.assertEqual(info["latest_full_display"], "2026-11-27 16:06")
        self.assertTrue(info["ready"])

    def test_regression_copied_set_root_mtime_newer_than_snapshot_names(self):
        # `cp -r` without `-p` makes the root's `parts` mtime "now"; the root
        # used to sort first and be picked as latest_full over snapshots/*-full.
        root = make_standard_set(self.root)
        os.utime(os.path.join(root, "parts"), (_ts(2026, 12, 31, 23, 0),) * 2)
        info = bs.inspect_backup_set(root)
        self.assertTrue(info["timeline"][-1]["is_root"])
        self.assertEqual(info["timeline"][0]["name"], "2026-12-05-1400-diff")
        self.assertEqual(info["latest_full_name"], "2026-12-01-0900-full")
        self.assertEqual(info["latest_activity_display"], "2026-12-05 14:00")

    def test_root_is_latest_full_when_snapshots_are_only_diffs(self):
        root = make_full_point(
            os.path.join(self.root, "SET"), parts_mtime=_ts(2026, 11, 20, 10, 0)
        )
        make_diff_point(os.path.join(root, "snapshots", "2026-11-21-1000-diff"), "../..", "SET")
        info = bs.inspect_backup_set(root)
        self.assertTrue(info["latest_full_is_root"])
        self.assertEqual(info["timeline"][0]["name"], "2026-11-21-1000-diff")

    def test_diff_folder_is_never_a_backup_set_root(self):
        d = make_diff_point(os.path.join(self.root, "x-diff-seekzilla"), "../base", "base")
        self.assertIsNone(bs.inspect_backup_set(d))

    def test_renamed_and_moved_set_keeps_relative_path_resolution(self):
        root = make_standard_set(self.root)
        other_parent = os.path.join(self.root, "other-usb")
        os.makedirs(other_parent)
        moved = os.path.join(other_parent, "Renamed-PC1")
        shutil.move(root, moved)
        info = bs.inspect_backup_set(moved)
        by_name = {p["name"]: p for p in info["timeline"]}
        self.assertEqual(by_name["2026-11-25-1830-diff"]["base_resolved_realpath"], moved)
        self.assertEqual(
            by_name["2026-12-05-1400-diff"]["base_resolved_realpath"],
            os.path.join(moved, "snapshots", "2026-12-01-0900-full"),
        )
        # The restore engine resolves the same relative_path.
        diff_dir = os.path.join(moved, "snapshots", "2026-11-25-1830-diff")
        manifest = df.load_diff_manifest(diff_dir)
        self.assertEqual(os.path.realpath(df.resolve_base_dir(diff_dir, manifest)), moved)

    # --- regressions -------------------------------------------------

    def test_regression_interrupted_diff_snapshot_is_not_used_as_latest_full(self):
        # A differential backup interrupted before its first partition holds only
        # metadata (no rzdiff artifact) and used to be picked as the newest Full.
        root = make_full_point(
            os.path.join(self.root, "SET"), parts_mtime=_ts(2026, 11, 20, 10, 0)
        )
        make_full_point(
            os.path.join(root, "snapshots", "2026-11-30-0800-diff"), images=False
        )
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["timeline"][0]["name"], "2026-11-30-0800-diff")
        self.assertFalse(info["timeline"][0]["has_ptcl_images"])
        self.assertTrue(info["latest_full_is_root"])
        self.assertEqual(info["latest_full_dir"], root)

    def test_regression_symlinked_snapshots_dir_is_ignored(self):
        make_full_point(os.path.join(self.root, "OTHER-PC-sda"))
        root = make_full_point(os.path.join(self.root, "SET"))
        # snapshots -> parent folder: would list every other backup as a "snapshot".
        os.symlink(self.root, os.path.join(root, "snapshots"))
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["snapshot_count"], 1)
        self.assertIsNone(bs.snapshots_root(root))

    def test_regression_corrupt_manifest_types_do_not_crash(self):
        root = make_full_point(os.path.join(self.root, "SET"))
        bad1 = os.path.join(root, "snapshots", "2026-11-30-0800-diff")
        make_diff_point(bad1, "../..", "SET")
        _write(os.path.join(bad1, df.DIFF_MANIFEST_FILENAME), json.dumps({"base_image": ["x"]}))
        bad2 = os.path.join(root, "snapshots", "2026-11-30-0900-diff")
        make_diff_point(bad2, "../..", "SET")
        _write(
            os.path.join(bad2, df.DIFF_MANIFEST_FILENAME),
            json.dumps({"base_image": {"relative_path": 5, "suggested_dir_name": ["y"]}}),
        )
        bad3 = os.path.join(root, "snapshots", "2026-11-30-1000-diff")
        make_diff_point(bad3, "../..", "SET")
        _write(os.path.join(bad3, df.DIFF_MANIFEST_FILENAME), "{not json")
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["snapshot_count"], 4)
        for p in info["timeline"]:
            if p["kind"] == "diff":
                self.assertTrue(p["base_missing"], p["name"])
                self.assertIsNone(p["base_resolved_realpath"])

    def test_unreadable_snapshots_folder_keeps_root(self):
        root = make_standard_set(self.root)
        snap_root = os.path.join(root, "snapshots")
        real_listdir = os.listdir

        def fake_listdir(path):
            if os.path.normpath(path) == snap_root:
                raise PermissionError(13, "Permission denied", path)
            return real_listdir(path)

        with mock.patch("backup_set.os.listdir", side_effect=fake_listdir):
            info = bs.inspect_backup_set(root)
        self.assertEqual(info["snapshot_count"], 1)
        self.assertTrue(info["latest_full_is_root"])

    def test_unreadable_set_folder_is_skipped(self):
        root = make_full_point(os.path.join(self.root, "SET"))
        real_listdir = os.listdir

        def fake_listdir(path):
            if os.path.normpath(path) == root:
                raise PermissionError(13, "Permission denied", path)
            return real_listdir(path)

        with mock.patch("backup_set.os.listdir", side_effect=fake_listdir):
            self.assertIsNone(bs.inspect_backup_set(root))
            res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], {})
        self.assertEqual(res["drives"]["/dev/sda"]["backup_sets"], [])

    def test_regression_unrelated_folder_is_rejected_without_bhash_inspection(self):
        photos = os.path.join(self.root, "Photos")
        os.makedirs(photos)
        for i in range(50):
            _write(os.path.join(photos, "IMG_%04d.jpg" % i), "x")
        with mock.patch(
            "backup_set._bh.inspect_base_dir_bhash_status",
            side_effect=AssertionError("must not inspect unrelated folders"),
        ):
            self.assertIsNone(bs.is_valid_backup_point_dir(photos))

    def test_timestamp_parsing(self):
        ts, disp = bs.parse_timestamp_from_name("2026-11-25-1830-diff")
        self.assertEqual(disp, "2026-11-25 18:30")
        self.assertEqual(ts, _ts(2026, 11, 25, 18, 30))
        self.assertEqual(bs.parse_timestamp_from_name("PC1-Win11"), (None, None))
        self.assertEqual(bs.parse_timestamp_from_name("2026-13-40-9999-x"), (None, None))


# ----------------------------------------------------------------------
# 2. Multi-PC / same model + capacity / UUID filtering / fallbacks
# ----------------------------------------------------------------------

MODEL_LSBLK = "Samsung SSD 870 EVO 1TB"
MODEL_PARTED = "ATA Samsung SSD 870 (scsi)"


class DriveMatchingTest(_TmpDirMixin, unittest.TestCase):
    def _pc_set(self, name, uuids, disk="sda", parts=("sda1", "sda2", "sda3"), **kw):
        lines = [blkid_line(p, u) for p, u in zip(parts, uuids)]
        # Whole-system blkid.list: other disks + loop devices are present too.
        lines += [
            blkid_line("sdb1", "other-disk-uuid-1"),
            blkid_line("loop0", None, fstype="squashfs"),
        ]
        kw.setdefault("blkdev_rows", [(disk, "8G", MODEL_LSBLK)])
        kw.setdefault("parted_model", MODEL_PARTED)
        return make_full_point(
            os.path.join(self.root, name), disk=disk, parts=parts, blkid_lines=lines, **kw
        )

    def test_same_model_same_capacity_different_uuid_is_filtered(self):
        pc1 = self._pc_set("PC1-sda", ["u-pc1-1", "u-pc1-2", "u-pc1-3"])
        self._pc_set("PC2-sda", ["u-pc2-1", "u-pc2-2", "u-pc2-3"])
        state = {
            "/dev/sda": live_drive(
                8 * GIB, MODEL_PARTED, {"sda1": "u-pc1-1", "sda2": "U-PC1-2", "sda3": "u-pc1-3"}
            )
        }
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        sets = res["drives"]["/dev/sda"]["backup_sets"]
        self.assertEqual([s["set_dir"] for s in sets], [pc1])
        self.assertTrue(sets[0]["uuid_match"])
        self.assertEqual(res["other_backups_count"], 1)
        choice = res["drives"]["/dev/sda"]["default_choice"]
        self.assertEqual(choice["action"], "existing_diff")
        self.assertEqual(choice["set_dir"], pc1)
        self.assertEqual(choice["base_dir"], pc1)

    def test_blkid_list_other_disks_and_partuuid_are_not_used(self):
        folder = make_full_point(
            os.path.join(self.root, "SET"),
            blkid_lines=[
                blkid_line("sda1", "aaaa-1111", partuuid="live-uuid-x"),
                blkid_line("sda2", None, partuuid="live-uuid-y"),
                blkid_line("sdb1", "bbbb-2222"),
                blkid_line("sdb2", "live-uuid-z"),
                blkid_line("nvme0n1p1", "cccc-3333"),
                blkid_line("loop0", "dddd-4444", fstype="squashfs"),
            ],
        )
        entries = os.listdir(folder)
        self.assertEqual(
            bs.read_blkid_uuids(folder, entries, ["sda"], ["sda1", "sda2"]), {"aaaa-1111"}
        )
        # Live sda carries UUIDs equal to a PARTUUID and to another disk's UUID:
        # neither may count as a match -> strict mismatch -> filtered out.
        state = {
            "/dev/sda": live_drive(
                8 * GIB, "", {"sda1": "live-uuid-x", "sda2": "live-uuid-y", "sda3": "live-uuid-z"}
            )
        }
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        self.assertEqual(res["drives"]["/dev/sda"]["backup_sets"], [])
        self.assertEqual(res["other_backups_count"], 1)

    def test_regression_nvme_namespace_is_not_a_partition_of_another(self):
        self.assertTrue(bs.is_partition_of_disk("nvme0n1p1", "nvme0n1"))
        self.assertTrue(bs.is_partition_of_disk("sda12", "sda"))
        self.assertTrue(bs.is_partition_of_disk("mmcblk0p2", "mmcblk0"))
        self.assertFalse(bs.is_partition_of_disk("nvme0n10", "nvme0n1"))
        self.assertFalse(bs.is_partition_of_disk("nvme0n11p1", "nvme0n1"))
        self.assertFalse(bs.is_partition_of_disk("sdab1", "sda"))
        self.assertFalse(bs.is_partition_of_disk("mmcblk0boot0", "mmcblk0"))
        self.assertFalse(bs.is_partition_of_disk("sda", "sda"))
        folder = make_full_point(
            os.path.join(self.root, "SET"),
            disk="nvme0n1",
            parts=("nvme0n1p1",),
            blkid_lines=[
                blkid_line("nvme0n1p1", "mine-1"),
                blkid_line("nvme0n10", "other-namespace"),
                blkid_line("nvme0n1", "whole-disk-fs"),
            ],
        )
        self.assertEqual(
            bs.read_blkid_uuids(folder, os.listdir(folder), ["nvme0n1"], []),
            {"mine-1", "whole-disk-fs"},
        )

    def test_without_blkid_list_falls_back_to_blkdev_and_parted(self):
        a = make_full_point(
            os.path.join(self.root, "A-sda"),
            blkdev_rows=[("sda", "8G", MODEL_LSBLK)],
            parted_model=MODEL_PARTED,
        )
        make_full_point(  # wrong capacity
            os.path.join(self.root, "B-sda"),
            blkdev_rows=[("sda", "16G", MODEL_LSBLK)],
            parted_model=MODEL_PARTED,
        )
        make_full_point(  # wrong model
            os.path.join(self.root, "C-sda"),
            blkdev_rows=[("sda", "8G", "WDC WD10EZEX-08WN4A0")],
            parted_model="ATA WDC WD10EZEX-08W (scsi)",
        )
        state = {"/dev/sda": live_drive(8 * GIB, MODEL_PARTED, {"sda1": "u1", "sda2": "u2"})}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        sets = res["drives"]["/dev/sda"]["backup_sets"]
        self.assertEqual([s["set_dir"] for s in sets], [a])
        self.assertIsNone(sets[0]["uuid_match"])
        self.assertEqual(res["other_backups_count"], 2)

    def test_fourth_partition_added_still_matches(self):
        pc1 = self._pc_set("PC1-sda", ["u1", "u2", "u3"])
        state = {
            "/dev/sda": live_drive(
                8 * GIB, MODEL_PARTED, {"sda1": "u1", "sda2": "u2", "sda3": "u3", "sda4": "u4-new"}
            )
        }
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        sets = res["drives"]["/dev/sda"]["backup_sets"]
        self.assertEqual([s["set_dir"] for s in sets], [pc1])
        self.assertEqual(sets[0]["overlap_count"], 3)
        self.assertEqual(sets[0]["selected_part_count"], 4)
        self.assertEqual(sets[0]["matched_partitions"], ["sda1", "sda2", "sda3"])

    def test_multi_drive_each_drive_gets_its_own_sets_newest_first(self):
        old = self._pc_set("2026-11-01-1000-img-seekzilla-sda", ["u1", "u2", "u3"])
        new = self._pc_set("2026-11-20-1000-img-seekzilla-sda", ["u1", "u2", "u3"])
        nv = make_full_point(
            os.path.join(self.root, "DATA-nvme0n1"),
            disk="nvme0n1",
            parts=("nvme0n1p1",),
            blkid_lines=[blkid_line("nvme0n1p1", "nv-1")],
        )
        state = {
            "/dev/sda": live_drive(8 * GIB, MODEL_PARTED, {"sda1": "u1", "sda2": "u2", "sda3": "u3"}),
            "/dev/nvme0n1": live_drive(500 * GIB, "", {"nvme0n1p1": "nv-1"}),
        }
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda", "/dev/nvme0n1"], state)
        self.assertEqual(
            [s["set_dir"] for s in res["drives"]["/dev/sda"]["backup_sets"]], [new, old]
        )
        self.assertEqual(
            [s["set_dir"] for s in res["drives"]["/dev/nvme0n1"]["backup_sets"]], [nv]
        )
        self.assertEqual(res["drives"]["/dev/sda"]["default_choice"]["set_dir"], new)
        self.assertEqual(res["other_backups_count"], 0)

    def test_default_choice_base_is_newest_full_snapshot(self):
        root = make_standard_set(self.root, name="PC1-sda")
        # The live drive has the set's partitions (overlap > 0 is required
        # for a default since the S4 fix).
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}, "/dev/sda2": {}}}}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        choice = res["drives"]["/dev/sda"]["default_choice"]
        self.assertEqual(choice["set_dir"], root)
        self.assertEqual(
            choice["base_dir"], os.path.join(root, "snapshots", "2026-12-01-0900-full")
        )

    def test_drifted_device_name_is_listed_but_not_default(self):
        old = make_full_point(
            os.path.join(self.root, "OLD-sdb"),
            disk="sdb",
            parts=("sdb1",),
            blkid_lines=[blkid_line("sdb1", "drift-uuid")],
            blkdev_rows=[("sdb", "8G", MODEL_LSBLK)],
        )
        state = {"/dev/sda": live_drive(8 * GIB, MODEL_PARTED, {"sda1": "drift-uuid"})}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        sets = res["drives"]["/dev/sda"]["backup_sets"]
        self.assertEqual([s["set_dir"] for s in sets], [old])
        self.assertTrue(sets[0]["drifted"])
        self.assertEqual(sets[0]["base_drive_name"], "sdb")
        self.assertEqual(res["drives"]["/dev/sda"]["default_choice"]["action"], "new_full")

    def test_regression_multi_disk_blkdev_compares_this_disks_row(self):
        # Clonezilla savedisk "sda sdb": blkdev.list has 2 rows; sdb must be
        # compared against the sdb row (16G), not the first (sda, 8G) row.
        multi = make_full_point(
            os.path.join(self.root, "CZ-multi"),
            disk="sda",
            extra_disks=("sdb",),
            parts=("sda1", "sdb1"),
            blkdev_rows=[("sda", "8G", MODEL_LSBLK), ("sdb", "16G", "WDC WD10EZEX-08WN4A0")],
        )
        state = {
            "/dev/sdb": live_drive(16 * GIB, "ATA WDC WD10EZEX-08W (scsi)", {"sdb1": "x"}),
        }
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sdb"], state)
        self.assertEqual(
            [s["set_dir"] for s in res["drives"]["/dev/sdb"]["backup_sets"]], [multi]
        )
        info = bs.inspect_backup_set(multi)
        self.assertEqual([r["kname"] for r in info["blkdev_rows"]], ["sda", "sdb"])
        self.assertEqual(info["blkdev"]["kname"], "sda")  # unchanged meaning
        # A live sdb of another size is still rejected.
        state["/dev/sdb"]["capacity"] = 32 * GIB
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sdb"], state)
        self.assertEqual(res["drives"]["/dev/sdb"]["backup_sets"], [])

    def test_legacy_flat_diff_is_counted_and_attached(self):
        base = make_full_point(os.path.join(self.root, "2026-11-27-1606-img-seekzilla"))
        make_diff_point(
            os.path.join(self.root, "2026-11-28-0900-diff-seekzilla"),
            "../2026-11-27-1606-img-seekzilla",
            "2026-11-27-1606-img-seekzilla",
        )
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], {})
        sets = res["drives"]["/dev/sda"]["backup_sets"]
        self.assertEqual([s["set_dir"] for s in sets], [base])
        self.assertEqual(res["legacy_flat_diff_count"], 1)
        self.assertEqual(
            [d["name"] for d in sets[0]["legacy_sibling_diffs"]],
            ["2026-11-28-0900-diff-seekzilla"],
        )

    def test_damaged_folder_does_not_abort_discovery(self):
        good = make_full_point(os.path.join(self.root, "GOOD-sda"))
        bad = make_full_point(os.path.join(self.root, "BAD-sda"))
        real_inspect = bs.inspect_backup_set

        def flaky(path):
            if path == bad:
                raise RuntimeError("damaged folder")
            return real_inspect(path)

        with mock.patch("backup_set.inspect_backup_set", side_effect=flaky):
            res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], {})
        self.assertEqual([s["set_dir"] for s in res["drives"]["/dev/sda"]["backup_sets"]], [good])

    def test_missing_parent_dir(self):
        res = bs.discover_per_drive_backup_sets(
            os.path.join(self.root, "nope"), ["/dev/sda"], {}
        )
        self.assertEqual(res["drives"]["/dev/sda"]["default_choice"]["action"], "new_full")


# ----------------------------------------------------------------------
# 3. plan_backup_destinations() / default_step5_name()
# ----------------------------------------------------------------------


class PlanBackupDestinationsTest(_TmpDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.set_a = make_standard_set(self.root, name="PC1-sda")
        self.set_b = make_full_point(os.path.join(self.root, "PC1-nvme0n1"), disk="nvme0n1")

    def plan(self, name, choices, keys=("/dev/sda", "/dev/nvme0n1")):
        return bs.plan_backup_destinations(self.root, name, list(keys), choices)

    def test_all_new_full_single_and_multi(self):
        plan, err = self.plan("2026-11-29-1400-img-seekzilla", {}, keys=["/dev/sda"])
        self.assertIsNone(err)
        self.assertEqual(
            plan["dest_dirs_by_drive"]["/dev/sda"],
            os.path.join(self.root, "2026-11-29-1400-img-seekzilla"),
        )
        self.assertEqual(plan["modes_by_drive"]["/dev/sda"], "new_full")
        self.assertEqual(plan["diff_base_dirs_by_drive"], {})
        plan, err = self.plan("2026-11-29-1400-img-seekzilla", {})
        self.assertIsNone(err)
        self.assertEqual(
            list(plan["dest_dirs_by_drive"].values()),
            [
                os.path.join(self.root, "2026-11-29-1400-img-seekzilla-sda"),
                os.path.join(self.root, "2026-11-29-1400-img-seekzilla-nvme0n1"),
            ],
        )
        self.assertEqual(plan["existing_conflicts"], [])

    def test_all_existing_diff_uses_newest_full_as_base(self):
        choices = {
            "/dev/sda": {"action": "existing_diff", "set_dir": self.set_a},
            "/dev/nvme0n1": {"action": "existing_diff", "set_dir": self.set_b},
        }
        plan, err = self.plan("2026-11-29-1400-diff", choices)
        self.assertIsNone(err)
        self.assertEqual(
            plan["dest_dirs_by_drive"]["/dev/sda"],
            os.path.join(self.set_a, "snapshots", "2026-11-29-1400-diff"),
        )
        self.assertEqual(
            plan["dest_dirs_by_drive"]["/dev/nvme0n1"],
            os.path.join(self.set_b, "snapshots", "2026-11-29-1400-diff"),
        )
        # Regression: without an explicit base_dir the base used to be the set
        # ROOT, ignoring the newer snapshots/2026-12-01-0900-full point.
        self.assertEqual(
            plan["diff_base_dirs_by_drive"]["/dev/sda"],
            os.path.join(self.set_a, "snapshots", "2026-12-01-0900-full"),
        )
        self.assertEqual(plan["diff_base_dirs_by_drive"]["/dev/nvme0n1"], self.set_b)
        self.assertEqual(plan["set_dirs_by_drive"]["/dev/sda"], self.set_a)

    def test_explicit_base_dir_is_kept_and_validated(self):
        choices = {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a, "base_dir": self.set_a}}
        plan, err = self.plan("ts", choices, keys=["/dev/sda"])
        self.assertIsNone(err)
        self.assertEqual(plan["diff_base_dirs_by_drive"]["/dev/sda"], self.set_a)
        for bad in (
            self.set_b,  # other backup set
            os.path.join(self.set_a, "snapshots", "2026-12-05-1400-diff"),  # a diff
            os.path.join(self.root, "missing"),
        ):
            choices["/dev/sda"]["base_dir"] = bad
            plan, err = self.plan("ts", choices, keys=["/dev/sda"])
            self.assertIsNone(plan, bad)
            self.assertTrue(err, bad)

    def test_all_existing_full(self):
        choices = {
            "/dev/sda": {"action": "existing_full", "set_dir": self.set_a},
            "/dev/nvme0n1": {"action": "existing_full", "set_dir": self.set_b},
        }
        plan, err = self.plan("2026-11-29-1400-full", choices)
        self.assertIsNone(err)
        self.assertEqual(
            plan["dest_dirs_by_drive"]["/dev/sda"],
            os.path.join(self.set_a, "snapshots", "2026-11-29-1400-full"),
        )
        self.assertEqual(plan["diff_base_dirs_by_drive"], {})

    def test_mixed_mode(self):
        choices = {
            "/dev/sda": {"action": "existing_diff", "set_dir": self.set_a},
            "/dev/nvme0n1": {"action": "new_full"},
        }
        plan, err = self.plan("2026-11-29-1400", choices)
        self.assertIsNone(err)
        self.assertEqual(
            plan["dest_dirs_by_drive"]["/dev/sda"],
            os.path.join(self.set_a, "snapshots", "2026-11-29-1400-diff"),
        )
        # Two drives in this backup: every new folder carries -<drive> (v2.2 rule).
        self.assertEqual(
            plan["dest_dirs_by_drive"]["/dev/nvme0n1"],
            os.path.join(self.root, "2026-11-29-1400-img-seekzilla-nvme0n1"),
        )
        self.assertEqual(
            plan["modes_by_drive"], {"/dev/sda": "existing_diff", "/dev/nvme0n1": "new_full"}
        )

    def test_double_suffix_guard(self):
        choices = {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a}}
        for name in ("ts-img-seekzilla", "ts-diff-seekzilla", "ts-full", "ts-diff"):
            plan, err = self.plan(name, choices, keys=["/dev/sda"])
            self.assertIsNone(err)
            self.assertEqual(
                os.path.basename(plan["dest_dirs_by_drive"]["/dev/sda"]), "ts-diff", name
            )
        choices = {"/dev/sda": {"action": "existing_full", "set_dir": self.set_a}}
        for name in ("ts-img-seekzilla", "ts-diff", "ts-full"):
            plan, err = self.plan(name, choices, keys=["/dev/sda"])
            self.assertEqual(
                os.path.basename(plan["dest_dirs_by_drive"]["/dev/sda"]), "ts-full", name
            )

    def test_regression_new_folder_never_gets_snapshot_plus_folder_suffix(self):
        # Mixed: Step 5 name left as "ts-diff" -> new folder
        # "ts-img-seekzilla-<drive>", not "ts-diff-img-seekzilla".
        choices = {
            "/dev/sda": {"action": "existing_diff", "set_dir": self.set_a},
            "/dev/nvme0n1": {"action": "new_full"},
        }
        plan, err = self.plan("ts-diff", choices)
        self.assertIsNone(err)
        self.assertEqual(
            os.path.basename(plan["dest_dirs_by_drive"]["/dev/nvme0n1"]),
            "ts-img-seekzilla-nvme0n1",
        )
        self.assertEqual(os.path.basename(plan["dest_dirs_by_drive"]["/dev/sda"]), "ts-diff")
        # Multiple new folders + "ts-full" -> "ts-img-seekzilla-<drive>".
        plan, err = self.plan("ts-full", {})
        self.assertEqual(
            [os.path.basename(p) for p in plan["dest_dirs_by_drive"].values()],
            ["ts-img-seekzilla-sda", "ts-img-seekzilla-nvme0n1"],
        )
        # Single new folder only: the user's exact name is kept (upstream behaviour).
        plan, err = self.plan("ts-diff", {}, keys=["/dev/sda"])
        self.assertEqual(os.path.basename(plan["dest_dirs_by_drive"]["/dev/sda"]), "ts-diff")

    def test_path_traversal_and_invalid_names_rejected(self):
        choices = {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a}}
        for name in ("", "   ", ".", "..", "../x", "a/b", "/abs", "a\\b", "x\x00y"):
            plan, err = self.plan(name, choices, keys=["/dev/sda"])
            self.assertIsNone(plan, repr(name))
            self.assertIn("valid", err)

    def test_conflict_detection(self):
        # Same backup set chosen for two drives -> same destination.
        choices = {
            "/dev/sda": {"action": "existing_diff", "set_dir": self.set_a},
            "/dev/nvme0n1": {"action": "existing_diff", "set_dir": self.set_a},
        }
        plan, err = self.plan("ts", choices)
        self.assertIsNone(plan)
        self.assertIn("same destination", err)
        # Existing destinations are reported (not silently overwritten).
        choices = {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a}}
        plan, err = self.plan("2026-11-25-1830-diff", choices, keys=["/dev/sda"])
        self.assertIsNone(err)
        self.assertEqual(
            plan["existing_conflicts"],
            [os.path.join(self.set_a, "snapshots", "2026-11-25-1830-diff")],
        )
        plan, err = self.plan("PC1-sda", {}, keys=["/dev/sda"])
        self.assertEqual(plan["existing_conflicts"], [self.set_a])

    def test_invalid_choices(self):
        plan, err = self.plan(
            "ts", {"/dev/sda": {"action": "existing_diff", "set_dir": os.path.join(self.root, "gone")}},
            keys=["/dev/sda"],
        )
        self.assertIsNone(plan)
        self.assertIn("does not exist", err)
        plan, err = self.plan("ts", {"/dev/sda": {"action": "bogus"}}, keys=["/dev/sda"])
        self.assertIsNone(plan)
        self.assertIn("Unknown", err)
        plan, err = bs.plan_backup_destinations(None, "ts", ["/dev/sda"], {})
        self.assertIsNone(plan)
        self.assertTrue(err)

    def test_regression_symlinked_snapshots_dir_rejected(self):
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.set_b, "snapshots"))
        for action in ("existing_diff", "existing_full"):
            plan, err = self.plan(
                "ts", {"/dev/nvme0n1": {"action": action, "set_dir": self.set_b}},
                keys=["/dev/nvme0n1"],
            )
            self.assertIsNone(plan, action)
            self.assertIn("symbolic link", err)

    def test_default_step5_name(self):
        ts = "2026-11-29-1400"
        self.assertEqual(bs.default_step5_name({}, ts), ts + "-img-seekzilla")
        self.assertEqual(
            bs.default_step5_name({"a": {"action": "new_full"}, "b": None}, ts),
            ts + "-img-seekzilla",
        )
        self.assertEqual(bs.default_step5_name({"a": {"action": "existing_diff"}}, ts), ts + "-diff")
        self.assertEqual(bs.default_step5_name({"a": {"action": "existing_full"}}, ts), ts + "-full")
        self.assertEqual(
            bs.default_step5_name(
                {"a": {"action": "existing_diff"}, "b": {"action": "new_full"}}, ts
            ),
            ts,
        )


# ----------------------------------------------------------------------
# 4. ImageFolderQuery: one row per backup set + snapshots_by_root_key
# ----------------------------------------------------------------------

PARTED_SECTORS = """Model: ATA VBOX HARDDISK (scsi)
Disk /dev/sda: 16777216s
Sector size (logical/physical): 512B/512B
Partition Table: gpt
Disk Flags:

Number  Start     End        Size       File system  Name  Flags
 1      2048s     1050623s   1048576s   ext4
"""


def make_clonezilla_point(path, notes=None, manifest_base=None):
    """Folder ClonezillaImage can parse (parted + MBR -> no partclone.info call)."""
    os.makedirs(path, exist_ok=True)
    _write(os.path.join(path, "disk"), "sda\n")
    _write(os.path.join(path, "parts"), "sda1\n")
    _write(os.path.join(path, "sda-pt.parted"), PARTED_SECTORS)
    with open(os.path.join(path, "sda-mbr"), "wb") as fh:
        fh.write(b"\x00" * 512)
    with open(os.path.join(path, "sda1.ext4-ptcl-img.zst.aa"), "wb") as fh:
        fh.write(b"\x28\xb5\x2f\xfd" + b"\x00" * 60)
    if notes is not None:
        _write(os.path.join(path, "rescuezilla.description.txt"), notes)
    if manifest_base is not None:
        rel, name = manifest_base
        manifest = df.make_manifest(
            base_relative_path=rel, base_suggested_dir_name=name, partitions={}
        )
        _write(os.path.join(path, df.DIFF_MANIFEST_FILENAME), json.dumps(manifest))
    return path


class _ListStore:
    def __init__(self):
        self.rows = []

    def clear(self):
        self.rows = []

    def append(self, row):
        self.rows.append(row)


class ImageFolderQuerySnapshotsTest(_TmpDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        import image_folder_query as ifq_mod

        self.ifq_mod = ifq_mod
        patches = [
            mock.patch.object(
                ifq_mod.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a)
            ),
            mock.patch.object(ifq_mod, "ErrorMessageModalPopup"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def make_query(self, path):
        q = self.ifq_mod.ImageFolderQuery.__new__(self.ifq_mod.ImageFolderQuery)
        q.image_dict = {}
        q.top_level_image_keys = []
        q.snapshots_by_root_key = {}
        q.ignore_folder_set = set()
        q.failed_to_read_image_dict = {}
        q.builder = mock.MagicMock()
        q.image_list_store = _ListStore()
        q.win = mock.MagicMock()
        q.icon_pixbufs = collections.defaultdict(lambda: None)
        q.query_path = path
        q.requested_stop_lock = threading.Lock()
        q.requested_stop = False
        q.image_folder_query_in_progress = False
        q.on_scan_complete_callback = None
        q.please_wait_popup = mock.MagicMock()
        return q

    def build_usb(self):
        pc1 = make_clonezilla_point(os.path.join(self.root, "PC1-sda"), notes="weekly")
        os.utime(os.path.join(pc1, "parts"), (_ts(2026, 11, 20, 10, 0),) * 2)
        snaps = os.path.join(pc1, "snapshots")
        make_clonezilla_point(
            os.path.join(snaps, "2026-11-25-1830-diff"), manifest_base=("../..", "PC1-sda")
        )
        make_clonezilla_point(os.path.join(snaps, "2026-12-01-0900-full"))
        make_clonezilla_point(
            os.path.join(snaps, "2026-12-05-1400-diff"),
            manifest_base=("../2026-12-01-0900-full", "2026-12-01-0900-full"),
        )
        os.makedirs(os.path.join(snaps, "empty-dir"))  # no `parts`: ignored
        # Legacy v2.0-v2.2 flat layout next to it.
        make_clonezilla_point(os.path.join(self.root, "2026-11-27-1606-img-seekzilla"))
        make_clonezilla_point(
            os.path.join(self.root, "2026-11-28-0900-diff-seekzilla"),
            manifest_base=("../2026-11-27-1606-img-seekzilla", "2026-11-27-1606-img-seekzilla"),
        )
        return pc1

    def test_one_row_per_backup_set_and_full_timeline(self):
        pc1 = self.build_usb()
        q = self.make_query(self.root)
        q.scan_image_directory()
        rows = q.image_list_store.rows
        root_key = os.path.join(pc1, "parts") + ":sda"
        self.assertEqual(
            sorted(r[0] for r in rows),
            sorted(
                [
                    root_key,
                    os.path.join(self.root, "2026-11-27-1606-img-seekzilla", "parts") + ":sda",
                    os.path.join(self.root, "2026-11-28-0900-diff-seekzilla", "parts") + ":sda",
                ]
            ),
        )
        self.assertEqual(len(q.top_level_image_keys), 3)
        self.assertEqual(list(q.snapshots_by_root_key.keys()), [root_key])
        points = q.snapshots_by_root_key[root_key]
        self.assertEqual(
            [p["name"] for p in points],
            ["2026-12-05-1400-diff", "2026-12-01-0900-full", "2026-11-25-1830-diff", "PC1-sda"],
        )
        self.assertEqual([p["kind"] for p in points], ["diff", "full", "diff", "full"])
        self.assertTrue(points[-1]["is_root"])
        self.assertEqual(points[0]["base_label"], "2026-12-01 09:00 Full")
        self.assertEqual(points[2]["base_label"], "Initial Full (2026-11-20 10:00)")
        self.assertFalse(points[0]["base_missing"])
        # Every point is restorable through image_dict by its key.
        for p in points:
            self.assertIs(q.image_dict[p["key"]], p["image"])
        row = next(r for r in rows if r[0] == root_key)
        self.assertEqual(row[7], "2026-12-05 14:00")
        # short enough for the fixed 100 px Description column
        self.assertTrue(row[8].startswith("[4 points]"), row[8])
        self.assertIn("weekly", row[8])
        # Legacy flat diff keeps its own row, tagged with its base.
        flat = q.image_dict[
            os.path.join(self.root, "2026-11-28-0900-diff-seekzilla", "parts") + ":sda"
        ]
        self.assertTrue(flat.is_rzdiff_image)
        self.assertEqual(flat.user_notes, "[Diff <- 2026-11-27-1606-img-seekzilla]")

    def test_regression_R17_upstream_root_without_img_id_is_complete(self):
        # Old Rescuezilla roots have no Info-img-id.txt: never [Incomplete],
        # and still the differential base.
        pc1 = make_clonezilla_point(os.path.join(self.root, "PC1-sda"))
        self.assertFalse(os.path.exists(os.path.join(pc1, bs.INFO_IMG_ID_FILENAME)))
        d1 = make_clonezilla_point(os.path.join(pc1, "snapshots", "2026-11-25-1830-diff"),
                                   manifest_base=("../..", "PC1-sda"))
        _write(os.path.join(d1, bs.INFO_IMG_ID_FILENAME), "IMG_ID=x\n")
        q = self.make_query(self.root)
        q.scan_image_directory()
        points = q.snapshots_by_root_key[os.path.join(pc1, "parts") + ":sda"]
        root_point = points[-1]
        self.assertTrue(root_point["is_root"])
        self.assertTrue(root_point["complete"], root_point["incomplete_reason"])
        self.assertTrue(points[0]["complete"], points[0]["incomplete_reason"])
        self.assertEqual(bs.inspect_backup_set(pc1)["latest_full_dir"], pc1)

    def test_regression_root_sorts_last_even_with_newer_mtime(self):
        pc1 = self.build_usb()
        os.utime(os.path.join(pc1, "parts"), (_ts(2026, 12, 31, 23, 0),) * 2)
        q = self.make_query(self.root)
        q.scan_image_directory()
        points = q.snapshots_by_root_key[os.path.join(pc1, "parts") + ":sda"]
        self.assertTrue(points[-1]["is_root"])
        self.assertEqual(points[0]["name"], "2026-12-05-1400-diff")

    def test_plain_folder_without_snapshots_is_unchanged(self):
        make_clonezilla_point(os.path.join(self.root, "A"), notes="n")
        q = self.make_query(self.root)
        q.scan_image_directory()
        self.assertEqual(len(q.image_list_store.rows), 1)
        self.assertEqual(q.snapshots_by_root_key, {})
        self.assertEqual(q.image_list_store.rows[0][8], "n")

    def test_regression_query_path_is_the_backup_set_itself(self):
        pc1 = self.build_usb()
        q = self.make_query(pc1)
        q.scan_image_directory()
        root_key = os.path.join(pc1, "parts") + ":sda"
        self.assertEqual([r[0] for r in q.image_list_store.rows], [root_key])
        self.assertEqual(len(q.snapshots_by_root_key[root_key]), 4)

    def test_regression_symlinked_snapshots_dir_is_not_scanned(self):
        pc1 = make_clonezilla_point(os.path.join(self.root, "PC1-sda"))
        elsewhere = os.path.join(self.root, "elsewhere")
        make_clonezilla_point(os.path.join(elsewhere, "2026-12-01-0900-full"))
        os.symlink(elsewhere, os.path.join(pc1, "snapshots"))
        q = self.make_query(self.root)
        q.scan_image_directory()
        self.assertEqual(q.snapshots_by_root_key, {})
        self.assertEqual(len(q.image_dict), 1)


# ----------------------------------------------------------------------
# 5. BackupManager: writes into <base>/snapshots/<snap> only
# ----------------------------------------------------------------------

M32 = 0xFFFFFFFF
BS = 4096
BPC = (1024 * 1024) // BS
TB = BPC * 5 + 13


def _zcrc(data):
    return zlib.crc32(data) ^ M32


def build_ptcl(blocks, totalblock, block_size=BS, bpcs=64):
    """Synthetic Partclone v0002 image (same format rules as test_diff_engine)."""
    used = sorted(blocks)
    head = struct.pack(
        "<16s14s4sH16sQQQQI",
        b"partclone-image\x00",
        b"0.3.27".ljust(14, b"\x00"),
        b"0002",
        0xC0DE,
        b"EXTFS".ljust(16, b"\x00"),
        totalblock * block_size,
        totalblock,
        len(used),
        len(used),
        block_size,
    )
    opts = struct.pack("<IHHHHIBB", 18, 2, 64, 0x20, 4, bpcs, 1, bh.BM_BIT)
    hdr = head + opts
    hdr += struct.pack("<I", _zcrc(hdr))
    bitmap = bytearray((totalblock + 7) // 8)
    for b in used:
        bitmap[b >> 3] |= 1 << (b & 7)
    out = bytearray(hdr + bytes(bitmap))
    out += struct.pack("<I", _zcrc(bytes(bitmap)))
    for gi in range(0, len(used), bpcs):
        group = b"".join(blocks[b] for b in used[gi : gi + bpcs])
        out += group
        out += struct.pack("<I", zlib.crc32(group) ^ M32)
    return bytes(out)


def make_images(seed=11):
    rng = random.Random(seed)
    used = sorted(b for b in range(TB) if rng.random() < 0.6)
    base = {b: rng.randbytes(BS) for b in used}
    v2 = dict(base)
    v2[min(b for b in base if BPC <= b < 2 * BPC)] = rng.randbytes(BS)
    v3 = dict(v2)
    v3[min(b for b in base if 3 * BPC <= b < 4 * BPC)] = rng.randbytes(BS)
    return build_ptcl(base, TB), build_ptcl(v2, TB), build_ptcl(v3, TB)


FAKE_PARTCLONE_CLONE = """#!{python}
import sys
args = sys.argv[1:]
src = args[args.index("--source") + 1]
with open(src, "rb") as fh:
    data = fh.read()
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
"""


class _Ui:
    def __init__(self):
        self.errors = []

    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return None

        return _noop

    def get_post_task_action(self):
        return "DO_NOTHING"

    def display_error_message(self, summary_message, heading=""):
        self.errors.append((heading, summary_message))


class _ListLogger:
    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines.append(text)


def _bm(dest_dir, diff_base_dir):
    bm = BackupManager(_Ui(), "test")
    bm.dest_dir = dest_dir
    bm.diff_base_dir = diff_base_dir
    bm._reset_rzdiff_state()
    return bm


class BackupManagerSnapshotGuardTest(_TmpDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.base = make_full_point(os.path.join(self.root, "PC1-sda"))

    def assertAllowed(self, dest, base=None):
        base = base or self.base
        self.assertEqual(_bm(dest, base).diff_base_dir, base, dest)

    def assertRefused(self, dest, base=None):
        self.assertIsNone(_bm(dest, base or self.base).diff_base_dir, dest)

    def test_allows_direct_snapshot_child_of_base(self):
        self.assertAllowed(os.path.join(self.base, "snapshots", "2026-11-29-1400-diff"))
        os.makedirs(os.path.join(self.base, "snapshots"))
        self.assertAllowed(os.path.join(self.base, "snapshots", "2026-11-29-1400-diff"))

    def test_allows_legacy_sibling_and_snapshot_full_base(self):
        self.assertAllowed(os.path.join(self.root, "2026-11-29-1400-diff-seekzilla"))
        snap_full = make_full_point(os.path.join(self.base, "snapshots", "2026-12-01-0900-full"))
        self.assertAllowed(os.path.join(self.base, "snapshots", "2026-12-05-1400-diff"), snap_full)

    def test_refuses_base_itself_and_any_other_subdirectory(self):
        for dest in (
            self.base,
            self.base + os.sep,
            os.path.join(self.base, "x"),
            os.path.join(self.base, "other", "x"),
            os.path.join(self.base, "snapshots"),
            os.path.join(self.base, "snapshots", "a", "b"),
            os.path.join(self.base, "snapshots", ".."),
            os.path.join(self.base, "snapshots", "..", "x"),
        ):
            self.assertRefused(dest)

    def test_regression_refuses_snapshots_below_a_snapshot_base(self):
        snap_full = make_full_point(os.path.join(self.base, "snapshots", "2026-12-01-0900-full"))
        self.assertRefused(os.path.join(snap_full, "snapshots", "x-diff"), snap_full)

    def test_refuses_snapshots_symlink_back_into_base(self):
        os.symlink(".", os.path.join(self.base, "snapshots"))
        self.assertRefused(os.path.join(self.base, "snapshots", "x-diff"))

    def test_prepare_snapshot_parent(self):
        dest = os.path.join(self.base, "snapshots", "2026-11-29-1400-diff")
        self.assertIsNone(backup_manager.prepare_backup_set_snapshot_parent(dest))
        self.assertTrue(os.path.isdir(os.path.join(self.base, "snapshots")))
        self.assertFalse(os.path.exists(dest))  # dest itself is left to os.mkdir
        self.assertIsNone(backup_manager.prepare_backup_set_snapshot_parent(dest))  # idempotent
        # Not below an image folder (no `parts`): nothing is created.
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        self.assertIsNone(
            backup_manager.prepare_backup_set_snapshot_parent(os.path.join(plain, "snapshots", "x"))
        )
        self.assertFalse(os.path.exists(os.path.join(plain, "snapshots")))
        # Ordinary upstream-style destination: untouched.
        self.assertIsNone(
            backup_manager.prepare_backup_set_snapshot_parent(os.path.join(self.root, "new-img"))
        )

    def test_regression_prepare_refuses_symlink_or_file(self):
        other = make_full_point(os.path.join(self.root, "PC2-sda"))
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(other, "snapshots"))
        err = backup_manager.prepare_backup_set_snapshot_parent(
            os.path.join(other, "snapshots", "x-full")
        )
        self.assertIn("symbolic link", err)
        _write(os.path.join(self.base, "snapshots"), "not a dir")
        err = backup_manager.prepare_backup_set_snapshot_parent(
            os.path.join(self.base, "snapshots", "x-full")
        )
        self.assertIn("not a folder", err)

    def _run_backup_until_mkdir(self, dest_dir, base=None):
        """Real BackupManager._do_backup_inner() up to (and including) its mkdir step."""
        ui = mock.MagicMock()
        bm = BackupManager(ui, "test")
        bm.dest_dir = dest_dir
        bm.diff_base_dir = base
        bm.partitions_to_backup = collections.OrderedDict()
        bm.requested_stop = False
        bm.is_rescue = False
        bm.is_cloning = False
        bm.selected_drive_key = "/dev/sda"
        # Anything after a successful mkdir would write clonezilla-img: make
        # it fail loudly instead so the test never gets that far silently.
        with mock.patch("builtins.open", side_effect=AssertionError("got past mkdir")):
            result = bm._do_backup_inner()
        return ui, result

    def test_regression_S6_do_backup_refuses_symlinked_or_file_snapshots(self):
        # Behaviour (not source text): `snapshots` is a symlink / a regular
        # file -> the backup fails, and nothing is created anywhere.
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        link = os.path.join(self.base, "snapshots")
        os.symlink(outside, link)
        before = sorted(os.listdir(self.base))
        for base in (None, self.base):
            ui, (ok, message) = self._run_backup_until_mkdir(
                os.path.join(link, "2026-11-29-1400-diff"), base=base
            )
            self.assertFalse(ok)
            kwargs = ui.completed_operation.call_args.kwargs
            self.assertFalse(kwargs["succeeded"])
            self.assertIn("symbolic link or not a folder", kwargs["message"])
            self.assertEqual(os.listdir(outside), [])
            self.assertEqual(sorted(os.listdir(self.base)), before)
        os.remove(link)
        _write(link, "not a folder")
        ui, (ok, message) = self._run_backup_until_mkdir(
            os.path.join(link, "2026-11-29-1400-diff"), base=self.base
        )
        self.assertFalse(ok)
        self.assertFalse(ui.completed_operation.call_args.kwargs["succeeded"])
        self.assertIn("symbolic link or not a folder", message)
        self.assertEqual(sorted(os.listdir(self.base)), before)
        with open(link, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "not a folder")


class BackupSetEndToEndTest(unittest.TestCase):
    """Real partition-level Full -> snapshots/*-diff -> snapshots/*-full -> diff,
    then move + rename the whole set and rebuild every point byte-exactly."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._td.name)
        self.bindir = os.path.join(self.root, "bin")
        os.makedirs(self.bindir)
        clone = FAKE_PARTCLONE_CLONE.format(python=sys.executable)
        for name in ("partclone.ext4", "partclone.dd"):
            p = os.path.join(self.bindir, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(clone)
            os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self._env = mock.patch.dict(
            os.environ,
            {
                "PATH": self.bindir + os.pathsep + os.environ.get("PATH", ""),
                "RESCUEZILLA_SEEKABLE_INDEX": "1",
            },
        )
        self._env.start()
        self.devdir = os.path.join(self.root, "dev")
        os.makedirs(self.devdir)
        self.usb = os.path.join(self.root, "usb")
        os.makedirs(self.usb)

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def _dev(self, name, data):
        path = os.path.join(self.devdir, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def _backup(self, dest_dir, img, base=None):
        self.assertIsNone(backup_manager.prepare_backup_set_snapshot_parent(dest_dir))
        os.mkdir(dest_dir)
        bm = BackupManager(_Ui(), "test")
        bm.logger = _ListLogger()
        bm.dest_dir = dest_dir
        bm.compression_dict = {"format": "zstd", "level": 1}
        bm.is_cloning = False
        bm.is_rescue = False
        bm.requested_stop = False
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        bm.at_least_one_non_fatal_error = False
        bm.failed_partition_count = 0
        bm.succeeded_partition_count = 0
        bm.partitions_to_backup = {}
        bm.diff_base_dir = base
        bm._reset_rzdiff_state()
        self.assertEqual(bm.diff_base_dir, base)
        dev = self._dev(os.path.basename(dest_dir), img)
        bm.partitions_to_backup[dev] = {"size": 1, "cumulative_bytes": 0}
        self.assertIsNone(
            bm._backup_partition_image(
                partition_key=dev,
                short_device_node="sda1",
                filesystem="ext4",
                env=Utility.get_env_C_locale(),
                total_size=1,
                partition_number=1,
            )
        )
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        ok, msg = bm._finalize_rzdiff_manifest()
        self.assertTrue(ok, msg)
        for fname, text in (("parts", "sda1\n"), ("disk", "sda\n"), ("clonezilla-img", "log\n")):
            _write(os.path.join(dest_dir, fname), text)
        # completed_backup() would write the completion marker now.
        _write(os.path.join(dest_dir, bs.INFO_IMG_ID_FILENAME), "IMG_ID=test\n")
        return dest_dir

    def _stream(self, diff_dir):
        out = io.BytesIO()
        ds.synthesize_partition_stream(diff_dir, None, "sda1", out)
        return out.getvalue()

    def test_full_diff_full_diff_then_move_and_rename(self):
        v1, v2, v3 = make_images()
        root = self._backup(os.path.join(self.usb, "PC1-sda"), v1)
        root_files = sorted(os.listdir(root))
        d1 = self._backup(os.path.join(root, "snapshots", "2026-11-25-1830-diff"), v2, base=root)
        f2 = self._backup(os.path.join(root, "snapshots", "2026-12-01-0900-full"), v2)
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["latest_full_dir"], f2)
        d2 = self._backup(
            os.path.join(root, "snapshots", "2026-12-05-1400-diff"), v3, base=info["latest_full_dir"]
        )
        # The base root only gained the `snapshots` folder.
        self.assertEqual(sorted(os.listdir(root)), sorted(root_files + ["snapshots"]))
        self.assertEqual(
            df.load_diff_manifest(d1)["base_image"]["relative_path"], os.path.join("..", "..")
        )
        self.assertEqual(
            df.load_diff_manifest(d2)["base_image"]["relative_path"],
            os.path.join("..", "2026-12-01-0900-full"),
        )
        self.assertEqual(self._stream(d1), v2)
        self.assertEqual(self._stream(d2), v3)

        info = bs.inspect_backup_set(root)
        self.assertEqual(
            [(p["name"], p["kind"]) for p in info["timeline"]],
            [
                ("2026-12-05-1400-diff", "diff"),
                ("2026-12-01-0900-full", "full"),
                ("2026-11-25-1830-diff", "diff"),
                ("PC1-sda", "full"),
            ],
        )
        self.assertTrue(info["ready"])

        # Move to another disk + rename: the timeline is still complete.
        other = os.path.join(self.root, "other-usb")
        os.makedirs(other)
        moved = os.path.join(other, "Renamed")
        shutil.move(root, moved)
        self.assertEqual(self._stream(os.path.join(moved, "snapshots", "2026-11-25-1830-diff")), v2)
        self.assertEqual(self._stream(os.path.join(moved, "snapshots", "2026-12-05-1400-diff")), v3)
        info = bs.inspect_backup_set(moved)
        self.assertFalse(any(p.get("base_missing") for p in info["timeline"]))



# ----------------------------------------------------------------------
# 6. v2.3 fix round 1 (logic review B1 / S2 / S3 / S4 / S5 / S6, UI review
#    U1 / U2 / U5): rewritten from the reviewers' experiments E1-E11.
# ----------------------------------------------------------------------


class IncompletePointRegressionTest(BackupSetEndToEndTest):
    """Real (fake-partclone) BackupManager points, as in the reviewer's E1-E4."""

    test_full_diff_full_diff_then_move_and_rename = None  # inherited, run once above

    def _backup_parts(self, dest_dir, parts_imgs, base=None, all_parts=None, img_id=False):
        """Partitions of one point; NO completion marker unless `img_id` (= interrupted)."""
        self.assertIsNone(backup_manager.prepare_backup_set_snapshot_parent(dest_dir))
        os.mkdir(dest_dir)
        bm = BackupManager(_Ui(), "test")
        bm.logger = _ListLogger()
        bm.dest_dir = dest_dir
        bm.compression_dict = {"format": "zstd", "level": 1}
        bm.is_cloning = False
        bm.is_rescue = False
        bm.requested_stop = False
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        bm.at_least_one_non_fatal_error = False
        bm.failed_partition_count = 0
        bm.succeeded_partition_count = 0
        bm.partitions_to_backup = {}
        bm.diff_base_dir = base
        self.assertIsNone(bm._reset_rzdiff_state())
        names = all_parts or list(parts_imgs)
        for fname, text in (
            ("parts", " ".join(names) + "\n"),
            ("disk", "sda\n"),
            ("clonezilla-img", "log\n"),
        ):
            _write(os.path.join(dest_dir, fname), text)
        for short, img in parts_imgs.items():
            dev = self._dev(os.path.basename(dest_dir) + "-" + short, img)
            bm.partitions_to_backup[dev] = {"size": 1, "cumulative_bytes": 0}
            self.assertIsNone(
                bm._backup_partition_image(
                    partition_key=dev, short_device_node=short, filesystem="ext4",
                    env=Utility.get_env_C_locale(), total_size=1, partition_number=1,
                )
            )
        if img_id:
            ok, msg = bm._finalize_rzdiff_manifest()
            self.assertTrue(ok, msg)
            _write(os.path.join(dest_dir, bs.INFO_IMG_ID_FILENAME), "IMG_ID=test\n")
        return bm

    def _root(self, name="PC1-sda", parts=None):
        a1, _a2, _a3 = make_images(seed=11)
        b1, _b2, _b3 = make_images(seed=12)
        root = os.path.join(self.usb, name)
        self._backup_parts(root, parts or {"sda1": a1, "sda2": b1}, img_id=True)
        return root

    def test_regression_E1_partial_full_snapshot_is_never_the_base(self):
        root = self._root()
        a2, _x, _y = make_images(seed=13)
        snap = os.path.join(root, "snapshots", "2026-12-01-0900-full")
        # interrupted after sda1: parts lists sda1 sda2, no completion marker
        self._backup_parts(snap, {"sda1": a2}, all_parts=["sda1", "sda2"])
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["latest_full_dir"], root)
        self.assertTrue(info["ready"])
        point = info["timeline"][0]
        self.assertEqual(point["name"], "2026-12-01-0900-full")
        self.assertFalse(point["complete"])
        self.assertIn("did not finish", point["incomplete_reason"])
        self.assertEqual(info["incomplete_count"], 1)
        # The interrupted point can not be forced as base either.
        base, err = bs.resolve_diff_base_dir(root, snap)
        self.assertIsNone(base)
        self.assertIn("incomplete", err)
        plan, err = bs.plan_backup_destinations(
            self.usb, "ts", ["/dev/sda"],
            {"/dev/sda": {"action": "existing_diff", "set_dir": root, "base_dir": snap}},
        )
        self.assertIsNone(plan)
        # Same folder WITH a marker but a missing partition image (old
        # single-disk "succeeded with some errors"): still incomplete.
        _write(os.path.join(snap, bs.INFO_IMG_ID_FILENAME), "IMG_ID=x\n")
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["latest_full_dir"], root)
        self.assertFalse(info["timeline"][0]["complete"])
        self.assertIn("sda2", info["timeline"][0]["incomplete_reason"])

    def test_regression_E3_incomplete_root_is_not_ready_and_never_default_diff(self):
        a1, _a2, _a3 = make_images(seed=31)
        root = os.path.join(self.usb, "PC1-sda")
        self._backup_parts(root, {"sda1": a1}, all_parts=["sda1", "sda2"], img_id=True)
        info = bs.inspect_backup_set(root)
        self.assertFalse(info["has_complete_full"])
        self.assertFalse(info["ready"])
        self.assertIsNone(info["latest_full_dir"])
        self.assertIn("No complete Full point", info["not_ready_reason"])
        self.assertIn("sda2", info["not_ready_reason"])
        self.assertFalse(info["timeline"][-1]["complete"])
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}, "/dev/sda2": {}}}}
        res = bs.discover_per_drive_backup_sets(self.usb, ["/dev/sda"], state)
        drive = res["drives"]["/dev/sda"]
        self.assertEqual([e["set_dir"] for e in drive["backup_sets"]], [root])  # still listed
        self.assertEqual(drive["default_choice"]["action"], "new_full")
        self.assertTrue(drive["backup_sets"][0]["diff_blocker"])
        plan, err = bs.plan_backup_destinations(
            self.usb, "ts", ["/dev/sda"], {"/dev/sda": {"action": "existing_diff", "set_dir": root}}
        )
        self.assertIsNone(plan)
        self.assertIn("No complete Full point", err)
        # A new complete Full point in snapshots/ is still allowed ...
        plan, err = bs.plan_backup_destinations(
            self.usb, "ts", ["/dev/sda"], {"/dev/sda": {"action": "existing_full", "set_dir": root}}
        )
        self.assertIsNone(err)
        snap = plan["dest_dirs_by_drive"]["/dev/sda"]
        a2, _b, _c = make_images(seed=33)
        b2, _d, _e = make_images(seed=34)
        self._backup_parts(snap, {"sda1": a2, "sda2": b2}, img_id=True)
        # ... and then becomes the base.
        info = bs.inspect_backup_set(root)
        self.assertTrue(info["has_complete_full"])
        self.assertEqual(info["latest_full_dir"], snap)

    def test_regression_E4_interrupted_diff_with_full_fallback_is_not_a_base(self):
        a1, _a2, _a3 = make_images(seed=41)
        b1, _b2, _b3 = make_images(seed=42)
        root = os.path.join(self.usb, "PC1-sda")
        self._backup_parts(root, {"sda1": a1}, img_id=True)
        snap = os.path.join(root, "snapshots", "2026-12-01-0900-diff")
        # new partition sda2 saved as full first, then the run stops (no manifest, no marker)
        self._backup_parts(snap, {"sda2": b1}, base=root, all_parts=["sda1", "sda2"])
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["timeline"][0]["name"], "2026-12-01-0900-diff")
        self.assertFalse(info["timeline"][0]["complete"])
        self.assertEqual(info["latest_full_dir"], root)

    def test_diff_named_point_where_every_partition_fell_back_to_full_is_complete(self):
        # The engine's documented outcome "no partition could be saved
        # differentially; this folder is a regular standalone full backup"
        # (successful: marker written, no manifest).
        a1, _a2, _a3 = make_images(seed=45)
        root = os.path.join(self.usb, "PC1-sda")
        self._backup_parts(root, {"sda1": a1}, img_id=True)
        snap = os.path.join(root, "snapshots", "2026-12-01-0900-diff")
        b1, _b2, _b3 = make_images(seed=46)
        self._backup_parts(snap, {"sda2": b1}, base=root, all_parts=["sda2"], img_id=True)
        self.assertFalse(os.path.exists(os.path.join(snap, df.DIFF_MANIFEST_FILENAME)))
        info = bs.inspect_backup_set(root)
        self.assertTrue(info["timeline"][0]["complete"], info["timeline"][0]["incomplete_reason"])
        self.assertEqual(info["latest_full_dir"], snap)

    def test_regression_E2_truncated_base_image_is_not_used(self):
        root = self._root()
        info = bs.inspect_backup_set(root)
        self.assertTrue(info["ready"])
        a2, _x, _y = make_images(seed=14)
        b2, _z, _w = make_images(seed=15)
        snap = os.path.join(root, "snapshots", "2026-12-01-0900-full")
        self._backup_parts(snap, {"sda1": a2, "sda2": b2}, img_id=True)
        self.assertEqual(bs.inspect_backup_set(root)["latest_full_dir"], snap)
        # power loss: the .rzbhash/.rzidx survived, the tail of the image did not
        aa = sorted(e for e in os.listdir(snap) if e.startswith("sda1.ext4-ptcl-img.zst."))
        path = os.path.join(snap, aa[0])
        size = os.path.getsize(path)
        with open(path, "r+b") as fh:
            fh.truncate(size // 2)
        self.assertTrue(bh.inspect_base_dir_bhash_status(snap)["ready"])  # index looks fine
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["latest_full_dir"], root)
        point = info["timeline"][0]
        self.assertFalse(point["complete"])
        self.assertIn("truncated", point["incomplete_reason"])
        self.assertIn("sda1", point["incomplete_reason"])
        base, err = bs.resolve_diff_base_dir(root, snap)
        self.assertIsNone(base)
        self.assertIn("truncated", err)
        # Truncate the root too: no usable base at all.
        aa = sorted(e for e in os.listdir(root) if e.startswith("sda2.ext4-ptcl-img.zst."))
        with open(os.path.join(root, aa[0]), "r+b") as fh:
            fh.truncate(10)
        info = bs.inspect_backup_set(root)
        self.assertFalse(info["has_complete_full"])
        self.assertFalse(info["ready"])
        self.assertIn("truncated", info["not_ready_reason"])

    def test_regression_E9b_E10_diff_refused_by_engine_fails_the_backup(self):
        root = self._root()
        snap = os.path.join(root, "snapshots", "2026-12-01-0900-full")
        a2, _x, _y = make_images(seed=16)
        b2, _z, _w = make_images(seed=17)
        self._backup_parts(snap, {"sda1": a2, "sda2": b2}, img_id=True)
        nested = os.path.join(snap, "snapshots", "2026-12-05-1400-diff")
        before = sorted(os.listdir(snap))
        ui = mock.MagicMock()
        bm = BackupManager(ui, "test")
        bm.dest_dir = nested
        bm.diff_base_dir = snap
        bm.partitions_to_backup = collections.OrderedDict()
        bm.requested_stop = False
        bm.is_rescue = False
        bm.is_cloning = False
        ok, message = bm._do_backup_inner()
        self.assertFalse(ok)
        self.assertIn("Refusing differential backup", message)
        kwargs = ui.completed_operation.call_args.kwargs
        self.assertFalse(kwargs["succeeded"])
        self.assertIn("Refusing differential backup", kwargs["message"])
        self.assertFalse(os.path.lexists(nested))
        self.assertEqual(sorted(os.listdir(snap)), before)  # no nested snapshots/
        # and the helper alone refuses nested snapshots as well
        self.assertIn(
            "recovery point", backup_manager.prepare_backup_set_snapshot_parent(nested)
        )

    def _completed_backup(self, dest_dir, failed=0, stop=False):
        ui = mock.MagicMock()
        ui.get_post_task_action.return_value = "DO_NOTHING"
        bm = BackupManager(ui, "test")
        bm.dest_dir = dest_dir
        bm.is_cloning = False
        bm.logger = None
        bm.backup_timestart = datetime.datetime.now()
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        bm.at_least_one_non_fatal_error = bool(failed)
        bm.failed_partition_count = failed
        bm.requested_stop = stop
        bm._single_backup_completed = False
        bm.completed_backup_callback = lambda _ok: None
        callbacks = []
        bm.completed_backup_callback = callbacks.append
        with mock.patch.object(Utility, "umount_warn_on_busy", return_value=(True, "")):
            bm.completed_backup(succeeded=True, message="")
        self.last_bm, self.last_callbacks = bm, callbacks
        return os.path.exists(os.path.join(dest_dir, bs.INFO_IMG_ID_FILENAME))

    def test_regression_late_cancel_is_reported_as_cancelled_not_success(self):
        # VM E2E bug #1: cancel_backup() after the last partition finished but
        # before completed_backup(): no marker is written, so the result must
        # be reported as cancelled / not successful (and the point incomplete).
        dest = os.path.join(self.usb, "late-cancel")
        os.makedirs(dest)
        _write(os.path.join(dest, "clonezilla-img"), "log\n")
        self.assertFalse(self._completed_backup(dest, stop=True))
        bm = self.last_bm
        self.assertEqual(self.last_callbacks, [False])
        self.assertTrue(bm.summary_message.startswith("Backup operation failed:"), bm.summary_message)
        self.assertNotIn("Backup saved successfully", bm.summary_message)
        self.assertIn("User requested operation to stop.", bm.summary_message)
        self.assertIn("incomplete", bm.summary_message)
        bm.ui_manager.display_error_message.assert_called()
        # Without a stop request the same call is a success with the marker.
        self.assertTrue(self._completed_backup(dest))
        self.assertEqual(self.last_callbacks, [True])
        self.assertIn("Backup saved successfully", self.last_bm.summary_message)

    def test_regression_single_drive_partial_backup_writes_no_completion_marker(self):
        dest = os.path.join(self.usb, "x")
        os.makedirs(dest)
        _write(os.path.join(dest, "clonezilla-img"), "log\n")
        # "Backup succeeded with some errors" (a failed partition) -> no marker
        self.assertFalse(self._completed_backup(dest, failed=1))
        self.assertFalse(self._completed_backup(dest, stop=True))
        self.assertTrue(self._completed_backup(dest, failed=0))


class RootCompletenessTest(_TmpDirMixin, unittest.TestCase):
    """The set root may be an upstream Rescuezilla / Clonezilla image: lenient."""

    def _root(self, parts, files, extra=None):
        path = os.path.join(self.root, "CZ")
        make_full_point(path, parts=parts, images=False, img_id=False)
        for f in files:
            _write(os.path.join(path, f), "x")
        for name, text in (extra or {}).items():
            _write(os.path.join(path, name), text)
        return path

    def test_partitions_that_never_have_an_image_are_not_missing(self):
        root = self._root(
            ("sda1", "sda2", "sda3", "sda4", "sda5", "sda6", "sda7", "sda8"),
            [
                "sda1.ntfs-ptcl-img.bz2.aa",   # partclone, any compression
                "sda2.ntfs-img.aa",             # ntfsclone
                "sda3.dd-img.aa",               # dd
                "sda4-ebr",                     # extended partition
                "swappt-sda5.info",             # swap
                "sda6.aa",                      # partimage
                "sda8.ext4-ptcl-img.gz",        # unsplit Clonezilla image
                "vg0-root.ext4-ptcl-img.gz.aa", # LVM logical volume image
            ],
            {"lvm_vg_dev.list": "vg0 /dev/sda7 XXXX-UUID\n"},
        )
        ok, reason = bs.check_point_completeness(root, is_root=True)
        self.assertTrue(ok, reason)
        # No Info-img-id.txt is required at the root.
        info = bs.inspect_backup_set(root)
        self.assertTrue(info["has_complete_full"])

    def test_partition_without_any_image_makes_the_root_incomplete(self):
        root = self._root(("sda1", "sda2", "sda10"), ["sda1.ext4-ptcl-img.zst.aa", "sda10.ext4-ptcl-img.zst.aa"])
        ok, reason = bs.check_point_completeness(root, is_root=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "No image for partition(s) sda2")

    def test_encrypted_image_is_reported_complete(self):
        root = self._root(("sda1",), ["ecryptfs.info"])
        self.assertEqual(bs.check_point_completeness(root, is_root=True), (True, ""))

    def test_snapshot_diff_needs_marker_and_a_valid_manifest(self):
        root = make_full_point(os.path.join(self.root, "SET"))
        good = make_diff_point(os.path.join(root, "snapshots", "2026-11-30-0800-diff"), "../..", "SET")
        bad = make_diff_point(os.path.join(root, "snapshots", "2026-11-30-0900-diff"), "../..", "SET")
        _write(os.path.join(bad, df.DIFF_MANIFEST_FILENAME), "{not json")
        nomark = make_diff_point(
            os.path.join(root, "snapshots", "2026-11-30-1000-diff"), "../..", "SET", img_id=False
        )
        self.assertEqual(bs.check_point_completeness(good), (True, ""))
        self.assertEqual(bs.check_point_completeness(bad), (False, "Differential manifest is unreadable"))
        self.assertFalse(bs.check_point_completeness(nomark)[0])
        info = bs.inspect_backup_set(root)
        self.assertEqual(info["incomplete_count"], 2)
        self.assertTrue(info["ready"])  # the root is still a good base


class DestinationInsideBackupSetTest(_TmpDirMixin, unittest.TestCase):
    """S2 / S3 / U1: the destination must never be (inside) a backup folder."""

    def setUp(self):
        super().setUp()
        self.set_a = make_standard_set(self.root, name="PC1-sda")
        self.state = {
            "/dev/sda": {"partitions": {"/dev/sda1": {}, "/dev/sda2": {}}},
            "/dev/sdb": {"partitions": {"/dev/sdb1": {}}},
        }

    def _check(self, parent):
        res = bs.discover_per_drive_backup_sets(parent, ["/dev/sda", "/dev/sdb"], self.state)
        problem = res["destination_problem"]
        self.assertIsNotNone(problem, parent)
        self.assertEqual(problem["set_dir"], self.set_a)
        self.assertEqual(problem["suggested_parent"], self.root)
        self.assertIn(self.root, problem["message"])
        for dk in ("/dev/sda", "/dev/sdb"):
            self.assertEqual(res["drives"][dk]["backup_sets"], [])
            self.assertEqual(res["drives"][dk]["default_choice"]["action"], "new_full")
        for choices in ({}, {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a}}):
            plan, err = bs.plan_backup_destinations(parent, "ts", ["/dev/sda", "/dev/sdb"], choices)
            self.assertIsNone(plan, parent)
            self.assertIn("choose the folder that contains it", err)

    def test_regression_E9_parent_is_the_set_root(self):
        self._check(self.set_a)

    def test_regression_E9b_parent_is_snapshots_or_a_point(self):
        self._check(os.path.join(self.set_a, "snapshots"))
        self._check(os.path.join(self.set_a, "snapshots", "2026-12-01-0900-full"))
        deeper = os.path.join(self.set_a, "snapshots", "2026-12-01-0900-full", "sub")
        os.makedirs(deeper)
        self._check(deeper)

    def test_regression_U1_new_folder_of_another_drive_inside_snapshots(self):
        # E15: sdb as New Folder into <sda set>/snapshots used to become the
        # newest Full point of the sda set (and replace its disk / UUIDs).
        snaps = os.path.join(self.set_a, "snapshots")
        plan, err = bs.plan_backup_destinations(
            snaps, "2026-11-29-0101-img-seekzilla", ["/dev/sdb"], {"/dev/sdb": {"action": "new_full"}}
        )
        self.assertIsNone(plan)
        self.assertIn(self.set_a, err)
        self.assertEqual(
            sorted(os.listdir(snaps)),
            ["2026-11-25-1830-diff", "2026-11-28-2100-diff", "2026-12-01-0900-full",
             "2026-12-05-1400-diff"],
        )

    def test_normal_parent_has_no_problem(self):
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], self.state)
        self.assertIsNone(res["destination_problem"])
        self.assertIsNone(bs.destination_problem(self.root))

    def test_regression_E10_set_dir_must_be_a_real_backup_set_root(self):
        snapfull = os.path.join(self.set_a, "snapshots", "2026-12-01-0900-full")
        for action in ("existing_diff", "existing_full"):
            plan, err = bs.plan_backup_destinations(
                self.root, "ts", ["/dev/sda"], {"/dev/sda": {"action": action, "set_dir": snapfull}}
            )
            self.assertIsNone(plan, action)
            self.assertIn("recovery point", err)
        photos = os.path.join(self.root, "Photos")
        os.makedirs(photos)
        plan, err = bs.plan_backup_destinations(
            self.root, "ts", ["/dev/sda"], {"/dev/sda": {"action": "existing_full", "set_dir": photos}}
        )
        self.assertIsNone(plan)
        self.assertIn("not a full backup folder", err)

    def test_regression_E11_dangling_symlink_destination_is_a_conflict(self):
        os.symlink("/nonexistent-target", os.path.join(self.set_a, "snapshots", "ts-diff"))
        plan, err = bs.plan_backup_destinations(
            self.root, "ts", ["/dev/sda"],
            {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a}},
        )
        self.assertIsNone(err)
        self.assertEqual(plan["existing_conflicts"], [os.path.join(self.set_a, "snapshots", "ts-diff")])

    def test_duplicate_destination_through_a_symlink_is_refused(self):
        link = os.path.join(self.root, "PC1-link")
        os.symlink(self.set_a, link)
        plan, err = bs.plan_backup_destinations(
            self.root, "ts", ["/dev/sda", "/dev/sdb"],
            {"/dev/sda": {"action": "existing_full", "set_dir": self.set_a},
             "/dev/sdb": {"action": "existing_full", "set_dir": link}},
        )
        self.assertIsNone(plan)
        self.assertIn("same destination", err)


class DefaultChoiceRegressionTest(_TmpDirMixin, unittest.TestCase):
    """S4 / U2 / U5: which folders may become a card's default."""

    def test_regression_E8_name_suffix_never_overrides_the_disk_file(self):
        make_full_point(os.path.join(self.root, "DATA-sda"), disk="sdb", parts=("sdb1",))
        state = {"/dev/sda": live_drive(8 * GIB, MODEL_PARTED, {"sda1": "x"})}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        self.assertEqual(res["drives"]["/dev/sda"]["backup_sets"], [])
        self.assertEqual(res["drives"]["/dev/sda"]["default_choice"]["action"], "new_full")
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], {})
        self.assertEqual(res["drives"]["/dev/sda"]["backup_sets"], [])
        # Without a `disk` file the name suffix is still the fallback.
        nodisk = make_full_point(os.path.join(self.root, "OLD-sda"))
        os.remove(os.path.join(nodisk, "disk"))
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        self.assertEqual([e["set_dir"] for e in res["drives"]["/dev/sda"]["backup_sets"]], [nodisk])

    def test_regression_no_overlapping_partition_is_never_the_default(self):
        make_full_point(os.path.join(self.root, "PC1-sda"), parts=("sda5",))
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}}}}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        drive = res["drives"]["/dev/sda"]
        self.assertEqual(len(drive["backup_sets"]), 1)
        self.assertEqual(drive["backup_sets"][0]["overlap_count"], 0)
        self.assertEqual(drive["default_choice"]["action"], "new_full")

    def test_regression_U2_not_indexable_folder_is_full_only_and_skipped_as_default(self):
        lz4 = make_full_point(os.path.join(self.root, "2026-11-28-0900-img-rescuezilla"),
                              images=False)
        for p in ("sda1", "sda2"):
            _write(os.path.join(lz4, p + ".ntfs-ptcl-img.lz4.aa"), "x")
        older = make_full_point(os.path.join(self.root, "2026-11-01-0900-img-seekzilla"))
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}, "/dev/sda2": {}}}}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        drive = res["drives"]["/dev/sda"]
        by_dir = {e["set_dir"]: e for e in drive["backup_sets"]}
        self.assertIn("lz4 compression", by_dir[lz4]["not_indexable_reason"])
        self.assertEqual(by_dir[lz4]["missing_images"], [])
        self.assertTrue(by_dir[lz4]["diff_blocker"])
        # newest folder is not indexable -> the next matching folder is the default
        self.assertEqual(drive["default_choice"]["set_dir"], older)
        shutil.rmtree(older)
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        self.assertEqual(res["drives"]["/dev/sda"]["default_choice"]["action"], "new_full")
        dd = make_full_point(os.path.join(self.root, "DD-sda"), images=False)
        for p in ("sda1", "sda2"):
            _write(os.path.join(dd, p + ".dd-ptcl-img.zst.aa"), "x")
        self.assertIn("partclone.dd", bs.inspect_backup_set(dd)["not_indexable_reason"])

    def test_regression_U5_multi_disk_image_is_never_a_default(self):
        multi = make_full_point(os.path.join(self.root, "CZ-2disks"), disk="sda",
                                extra_disks=("sdb",), parts=("sda1", "sdb1"))
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}}},
                 "/dev/sdb": {"partitions": {"/dev/sdb1": {}}}}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda", "/dev/sdb"], state)
        for dk in ("/dev/sda", "/dev/sdb"):
            drive = res["drives"][dk]
            self.assertEqual([e["set_dir"] for e in drive["backup_sets"]], [multi])
            self.assertTrue(drive["backup_sets"][0]["multi_disk"])
            self.assertEqual(drive["default_choice"]["action"], "new_full")


class NamingRegressionTest(_TmpDirMixin, unittest.TestCase):
    def test_two_drives_every_new_folder_gets_the_drive_suffix(self):
        root = make_full_point(os.path.join(self.root, "PC1-sda"))
        keys = ["/dev/sda", "/dev/nvme0n1"]
        mixed = {"/dev/sda": {"action": "existing_diff", "set_dir": root},
                 "/dev/nvme0n1": {"action": "new_full"}}
        for name, expected in (("2026-11-29-1400", "2026-11-29-1400-img-seekzilla-nvme0n1"),
                               ("weekly", "weekly-img-seekzilla-nvme0n1"),
                               ("ts-diff", "ts-img-seekzilla-nvme0n1")):
            plan, err = bs.plan_backup_destinations(self.root, name, keys, mixed)
            self.assertIsNone(err)
            self.assertEqual(os.path.basename(plan["dest_dirs_by_drive"]["/dev/nvme0n1"]), expected)
        # all new folders: same names as v2.2 compute_backup_dest_dirs()
        for name in ("2026-11-29-1400-img-seekzilla", "foo"):
            plan, err = bs.plan_backup_destinations(self.root, name, keys, {})
            self.assertEqual(
                dict(plan["dest_dirs_by_drive"]),
                dict(backup_manager.compute_backup_dest_dirs(os.path.join(self.root, name), keys)),
            )
        # one drive: the exact name
        plan, err = bs.plan_backup_destinations(self.root, "foo", ["/dev/nvme0n1"], {})
        self.assertEqual(plan["dest_dirs_by_drive"]["/dev/nvme0n1"], os.path.join(self.root, "foo"))



# ----------------------------------------------------------------------
# 7. Fix review #2: symbolic links around destinations (S-1), boundaries of
#    the "never misjudge an old backup" rules (S-2), sdaN.info (A-1),
#    duplicated refusal text in the batch summary (A-3).
# ----------------------------------------------------------------------


def _write_rzidx(path, total_compressed):
    import seekable_compressor as sc

    with open(path, "wb") as fh:
        fh.write(sc.serialize_seekidx(sc.CODEC_ZSTD, 4 << 20, [(0, 0), (total_compressed, 100)],
                                      total_compressed, 100))


class SymlinkDestinationRegressionTest(_TmpDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.set_a = make_standard_set(self.root, name="PC1-sda")
        self.snaps = os.path.join(self.set_a, "snapshots")
        self.point = os.path.join(self.snaps, "2026-12-01-0900-full")
        self.before = sorted(os.listdir(self.snaps))
        self.point_before = sorted(os.listdir(self.point))

    def _unchanged(self):
        self.assertEqual(sorted(os.listdir(self.snaps)), self.before)
        self.assertEqual(sorted(os.listdir(self.point)), self.point_before)

    def test_regression_S1_link_to_snapshots_as_destination(self):
        link = os.path.join(self.root, "link-to-snapshots")
        os.symlink(self.snaps, link)
        problem = bs.destination_problem(link)
        self.assertIsNotNone(problem)
        self.assertEqual(problem["set_dir"], self.set_a)
        self.assertEqual(problem["suggested_parent"], self.root)
        self.assertIn("symbolic link", problem["message"])
        res = bs.discover_per_drive_backup_sets(link, ["/dev/sdb"], {})
        self.assertIsNotNone(res["destination_problem"])
        plan, err = bs.plan_backup_destinations(link, "2026-12-06-1000-img-seekzilla", ["/dev/sdb"], {})
        self.assertIsNone(plan)
        # engine layer: the new folder is never created through the link
        dest = os.path.join(link, "2026-12-06-1000-img-seekzilla")
        self.assertTrue(backup_manager.is_backup_set_snapshot_dir(dest))
        self.assertIsNotNone(backup_manager.prepare_backup_set_snapshot_parent(dest))
        self._unchanged()

    def test_regression_S1_alias_of_a_point_is_not_a_backup_set(self):
        alias = os.path.join(self.root, "alias-point")
        os.symlink(self.point, alias)
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}, "/dev/sda2": {}}}}
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/sda"], state)
        self.assertEqual([e["set_dir"] for e in res["drives"]["/dev/sda"]["backup_sets"]],
                         [self.set_a])
        for action in ("existing_full", "existing_diff"):
            plan, err = bs.plan_backup_destinations(
                self.root, "2026-12-06-1000", ["/dev/sda"],
                {"/dev/sda": {"action": action, "set_dir": alias}})
            self.assertIsNone(plan, action)
            self.assertIn("recovery point", err)
        dest = os.path.join(alias, "snapshots", "2026-12-06-1000-full")
        self.assertIn("recovery point", backup_manager.prepare_backup_set_snapshot_parent(dest))
        self.assertFalse(os.path.lexists(os.path.join(self.point, "snapshots")))
        self._unchanged()

    def test_normal_spellings_are_still_accepted(self):
        state = {"/dev/sda": {"partitions": {"/dev/sda1": {}, "/dev/sda2": {}}}}
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            for parent in (self.root, self.root + os.sep, os.path.join(self.root, "."), "."):
                self.assertIsNone(bs.destination_problem(parent), parent)
                res = bs.discover_per_drive_backup_sets(parent, ["/dev/sda"], state)
                self.assertIsNone(res["destination_problem"], parent)
                self.assertEqual(len(res["drives"]["/dev/sda"]["backup_sets"]), 1, parent)
        finally:
            os.chdir(cwd)
        # set_dir that is a symbolic link to a NORMAL backup set still works
        link_set = os.path.join(self.root, "PC1-link")
        os.symlink(self.set_a, link_set)
        for action in ("existing_full", "existing_diff"):
            plan, err = bs.plan_backup_destinations(
                self.root, "2026-12-06-1000", ["/dev/sda"],
                {"/dev/sda": {"action": action, "set_dir": link_set}})
            self.assertIsNone(err, action)
            dest = plan["dest_dirs_by_drive"]["/dev/sda"]
            self.assertIsNone(backup_manager.prepare_backup_set_snapshot_parent(dest), action)
        # set_dir with a trailing slash
        plan, err = bs.plan_backup_destinations(
            self.root, "ts", ["/dev/sda"],
            {"/dev/sda": {"action": "existing_diff", "set_dir": self.set_a + os.sep}})
        self.assertIsNone(err)


class OldBackupBoundaryRegressionTest(_TmpDirMixin, unittest.TestCase):
    """Rules that must never misjudge an existing (upstream / older) backup."""

    def test_regression_R10_destination_inside_upstream_folder_without_img_id(self):
        up = make_full_point(os.path.join(self.root, "2026-01-01-img-rescuezilla"), img_id=False)
        os.remove(os.path.join(up, "clonezilla-img"))  # only `parts` + `disk` left as markers
        inside = os.path.join(up, "snapshots")
        os.makedirs(inside)
        problem = bs.destination_problem(inside)
        self.assertIsNotNone(problem)
        self.assertEqual(problem["set_dir"], up)
        plan, err = bs.plan_backup_destinations(inside, "x", ["/dev/sda"], {})
        self.assertIsNone(plan)

    def test_regression_R4_cciss_partition_names(self):
        root = make_full_point(os.path.join(self.root, "CCISS"), disk="cciss/c0d0",
                               parts=("cciss/c0d0p1",), images=False, img_id=False)
        _write(os.path.join(root, "cciss-c0d0p1.ext4-ptcl-img.gz.aa"), "x")
        self.assertEqual(bs.check_point_completeness(root, is_root=True), (True, ""))

    def test_regression_R21_lvm_pv_match_has_a_boundary(self):
        root = make_full_point(os.path.join(self.root, "LVM"), parts=("sda1", "sda2"),
                               images=False, img_id=False)
        _write(os.path.join(root, "sda1.ext4-ptcl-img.gz.aa"), "x")
        _write(os.path.join(root, "lvm_vg_dev.list"), "vg0 /dev/sda22 XXXX\n")
        _write(os.path.join(root, "vg0-root.ext4-ptcl-img.gz.aa"), "x")
        self.assertEqual(bs.check_point_completeness(root, is_root=True),
                         (False, "No image for partition(s) sda2"))
        _write(os.path.join(root, "lvm_vg_dev.list"), "vg0 /dev/sda2 XXXX\n")
        self.assertEqual(bs.check_point_completeness(root, is_root=True), (True, ""))

    def test_regression_R22_explicit_truncated_base_is_refused(self):
        root = make_full_point(os.path.join(self.root, "SET"), parts=("sda1",))
        old = make_full_point(os.path.join(root, "snapshots", "2026-11-01-0900-full"),
                              parts=("sda1",))
        make_full_point(os.path.join(root, "snapshots", "2026-12-01-0900-full"), parts=("sda1",))
        aa = os.path.join(old, "sda1.ntfs-ptcl-img.zst.aa")
        _write_rzidx(os.path.join(old, "Info-seekidx-sda1.rzidx"), os.path.getsize(aa) * 2)
        base, err = bs.resolve_diff_base_dir(root, old)
        self.assertIsNone(base)
        self.assertIn("truncated", err)
        _write_rzidx(os.path.join(old, "Info-seekidx-sda1.rzidx"), os.path.getsize(aa))
        self.assertEqual(bs.resolve_diff_base_dir(root, old), (old, None))

    def test_regression_A1_boot_reserved_info_marker_is_not_an_image(self):
        root = make_full_point(os.path.join(self.root, "WIN"), parts=("sda1", "sda2"),
                               images=False, img_id=False)
        _write(os.path.join(root, "sda1.info"), "sysreserved\n")  # written BEFORE imaging sda1
        _write(os.path.join(root, "sda2.ntfs-ptcl-img.gz.aa"), "x")
        self.assertEqual(bs.check_point_completeness(root, is_root=True),
                         (False, "No image for partition(s) sda1"))
        _write(os.path.join(root, "sda1.ntfs-ptcl-img.gz.aa"), "x")
        self.assertEqual(bs.check_point_completeness(root, is_root=True), (True, ""))
        _write(os.path.join(root, "sda3.aa"), "x")  # partimage still counts
        self.assertTrue(bs.partition_has_image(root, os.listdir(root), "sda3"))

    def test_regression_A3_batch_summary_shows_the_refusal_once(self):
        set_a = make_full_point(os.path.join(self.root, "A-sda"))
        ui = _Ui()
        ui.completed_operation = lambda callable_fn, succeeded, message: None
        bm = BackupManager(ui, "test")
        bm.backup_timestart = None
        bm.backup_jobs = [("/dev/sda", {}, os.path.join(set_a, "nested-diff"))]
        bm.diff_base_dirs_by_drive = {"/dev/sda": set_a}
        bm.compression_dict = {"format": "zstd", "level": 1}
        bm.is_rescue = False
        bm.is_cloning = False
        bm.requested_stop = False
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        with mock.patch.object(backup_manager.Utility, "umount_warn_on_busy", return_value=(True, "")):
            bm._do_multi_drive_backup()
        self.assertEqual(bm.summary_message.count("Refusing differential backup"), 1,
                         bm.summary_message)
        self.assertFalse(os.path.lexists(os.path.join(set_a, "nested-diff")))


if __name__ == "__main__":
    unittest.main()
