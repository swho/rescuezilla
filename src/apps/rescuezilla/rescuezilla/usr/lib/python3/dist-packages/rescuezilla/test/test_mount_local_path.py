# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Derived from Rescuezilla (Copyright (C) 2019-2025 Rescuezilla.com)
#   Added 2026-11-28 (Community Fork): Unit tests for SeekZilla v2.2.2
#   MountLocalPath same-partition rw mount reuse (GPL-3.0-or-later).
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
import errno
import os
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PKG_DIR not in sys.path:
    sys.path.insert(0, PKG_DIR)


def _import_mount_local_path():
    """Import mount_local_path cleanly in headless test environments."""
    import mount_local_path

    return mount_local_path


class _FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class MountLocalPathReuseTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.mnt = os.path.join(self._td.name, "backup")
        os.makedirs(self.mnt)
        self.mlp = _import_mount_local_path()

    def tearDown(self):
        self._td.cleanup()

    def test_is_already_mounted_rw_same_device(self):
        with mock.patch.object(
            self.mlp.Utility,
            "run",
            return_value=(_FakeProc(0, "/dev/sda1 rw,relatime,errors=remount-ro\n"), "", ""),
        ) as m_run, mock.patch.object(
            os.path, "realpath", side_effect=lambda p: "/dev/sda1" if p in ("/dev/sda1", "/dev/disk/by-label/BAK") else p
        ):
            self.assertTrue(self.mlp.MountLocalPath._is_already_mounted_rw("/dev/sda1", self.mnt))
            self.assertTrue(
                self.mlp.MountLocalPath._is_already_mounted_rw("/dev/disk/by-label/BAK", self.mnt)
            )
            cmd = m_run.call_args[0][1]
            self.assertIn("--mountpoint", cmd)
            self.assertNotIn("--target", cmd)

    def test_rejects_readonly_different_device_subvol_not_mounted_and_dead_fuse(self):
        # Read-only mount must NOT be reused
        with mock.patch.object(
            self.mlp.Utility, "run", return_value=(_FakeProc(0, "/dev/sda1 ro,relatime\n"), "", "")
        ):
            self.assertFalse(self.mlp.MountLocalPath._is_already_mounted_rw("/dev/sda1", self.mnt))

        # Different partition mounted at /mnt/backup
        with mock.patch.object(
            self.mlp.Utility, "run", return_value=(_FakeProc(0, "/dev/sdb1 rw,relatime\n"), "", "")
        ):
            self.assertFalse(self.mlp.MountLocalPath._is_already_mounted_rw("/dev/sda1", self.mnt))

        # Btrfs subvolume / bind mount bracket
        with mock.patch.object(
            self.mlp.Utility,
            "run",
            return_value=(_FakeProc(0, "/dev/sda1[/@] rw,relatime\n"), "", ""),
        ):
            self.assertFalse(self.mlp.MountLocalPath._is_already_mounted_rw("/dev/sda1", self.mnt))

        # Not mounted (findmnt rc=1)
        with mock.patch.object(
            self.mlp.Utility, "run", return_value=(_FakeProc(1, ""), "", "")
        ):
            self.assertFalse(self.mlp.MountLocalPath._is_already_mounted_rw("/dev/sda1", self.mnt))

        # Dead FUSE / ntfs-3g ENOTCONN
        with mock.patch.object(
            self.mlp.Utility, "run", return_value=(_FakeProc(0, "/dev/sda1 rw,relatime\n"), "", "")
        ), mock.patch.object(os, "listdir", side_effect=OSError(errno.ENOTCONN, "not connected")):
            self.assertFalse(self.mlp.MountLocalPath._is_already_mounted_rw("/dev/sda1", self.mnt))

    def test_do_mount_command_skips_umount_and_mount_when_already_mounted_rw(self):
        inst = self.mlp.MountLocalPath.__new__(self.mlp.MountLocalPath)
        inst.requested_stop_lock = threading.Lock()
        inst.requested_stop = False
        inst.please_wait_popup = types.SimpleNamespace(destroy=mock.Mock())
        inst.callback = mock.Mock()
        idle_calls = []

        with mock.patch.object(
            self.mlp.MountLocalPath, "_is_already_mounted_rw", return_value=True
        ), mock.patch.object(
            self.mlp.Utility, "umount_warn_on_busy"
        ) as m_umount, mock.patch.object(
            self.mlp.Utility, "interruptable_run"
        ) as m_mount, mock.patch.object(
            self.mlp.GLib, "idle_add", side_effect=lambda fn, *a: idle_calls.append((fn, a))
        ):
            inst._do_mount_command("/dev/sda1", self.mnt)
            m_umount.assert_not_called()
            m_mount.assert_not_called()

        self.assertEqual(len(idle_calls), 2)
        self.assertIs(idle_calls[0][0], inst.please_wait_popup.destroy)
        self.assertIs(idle_calls[1][0], inst.callback)
        self.assertEqual(idle_calls[1][1], (True, "", self.mnt))


if __name__ == "__main__":
    unittest.main()
