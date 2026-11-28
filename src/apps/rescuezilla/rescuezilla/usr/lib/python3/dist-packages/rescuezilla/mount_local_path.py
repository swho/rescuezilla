# ----------------------------------------------------------------------
#   Copyright (C) 2012 RedoBackup.org
#   Copyright (C) 2019-2025 Rescuezilla.com <rescuezilla@gmail.com>
#   Modified 2026-11-28 (Community Fork): SeekZilla v2.2.2 reuses an
#   already-mounted healthy read-write partition at destination_path instead
#   of needlessly unmounting and hitting 'target is busy' on Back -> Next
#   (GPL-3.0-or-later).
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
import os
import threading
import traceback

from utility import PleaseWaitModalPopup, Utility, _

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib  # noqa: E402


class MountLocalPath:
    def __init__(self, builder, callback, source_path, destination_path):
        self.destination_path = destination_path

        self.source_path = source_path
        self.destination_path = destination_path
        self.callback = callback

        self.requested_stop_lock = threading.Lock()
        self.requested_stop = False

        self.please_wait_popup = PleaseWaitModalPopup(
            builder,
            title=_("Please wait…"),
            message=_("Mounting…")
            + "\n\n"
            + _("Close this popup to cancel the mount operation."),
            on_close_callback=self.cancel_mount,
        )
        self.please_wait_popup.show()
        thread = threading.Thread(
            target=self._do_mount_command,
            args=(
                source_path,
                destination_path,
            ),
        )
        thread.daemon = True
        thread.start()

    def cancel_mount(self):
        with self.requested_stop_lock:
            self.requested_stop = True
        return

    def is_stop_requested(self):
        with self.requested_stop_lock:
            return self.requested_stop

    @staticmethod
    def _is_already_mounted_rw(source_path, destination_path):
        """Return True iff `source_path` is already mounted `rw` directly at
        `destination_path` and responds to `os.listdir` (not a dead FUSE mount).
        """
        if not source_path or not destination_path or not os.path.isdir(destination_path):
            return False
        process, _cmd, _fail = Utility.run(
            "Checking existing mount at destination",
            [
                "findmnt",
                "--raw",
                "--noheadings",
                "--first-only",
                "--output",
                "SOURCE,OPTIONS",
                "--mountpoint",
                destination_path,
            ],
            use_c_locale=True,
        )
        if process.returncode != 0:
            return False
        lines = (process.stdout or "").strip().splitlines()
        if not lines:
            return False
        parts = lines[0].split(None, 1)
        if len(parts) < 2:
            return False
        mounted_source, opts_str = parts[0], parts[1]
        # Only reuse direct partition mounts (skip bind/subvolume bracket syntax).
        if "[" in mounted_source:
            return False
        opts = {opt.strip() for opt in opts_str.split(",") if opt.strip()}
        if "rw" not in opts:
            return False
        try:
            same_dev = os.path.realpath(mounted_source) == os.path.realpath(source_path)
        except OSError:
            same_dev = mounted_source == source_path
        if not same_dev:
            return False
        try:
            os.listdir(destination_path)
        except OSError:
            return False
        return True

    def _do_mount_command(self, source_path, destination_path):
        try:
            if not os.path.exists(destination_path) and not os.path.isdir(
                destination_path
            ):
                os.mkdir(destination_path, 0o755)

            if self.is_stop_requested():
                GLib.idle_add(self.callback, False, _("Operation cancelled by user."))
                return

            # SeekZilla v2.2.2: if the exact same partition is already mounted rw
            # at destination_path (e.g. Step 4 -> Back -> Step 3 -> Next), reuse
            # it directly instead of unmounting and risking 'target is busy'.
            if self._is_already_mounted_rw(source_path, destination_path):
                print(
                    "Reusing existing rw mount of "
                    + str(source_path)
                    + " at "
                    + str(destination_path)
                )
                GLib.idle_add(self.please_wait_popup.destroy)
                GLib.idle_add(self.callback, True, "", destination_path)
                return

            # Ensure our own process cwd is never inside destination_path before umount.
            try:
                cwd_real = os.path.realpath(os.getcwd())
                dst_real = os.path.realpath(destination_path)
                if os.path.commonpath([cwd_real, dst_real]) == dst_real:
                    os.chdir("/")
            except (OSError, ValueError):
                pass

            is_unmounted, message = Utility.umount_warn_on_busy(destination_path)
            if not is_unmounted:
                GLib.idle_add(self.please_wait_popup.destroy)
                GLib.idle_add(self.callback, False, message)
                return

            if self.is_stop_requested():
                GLib.idle_add(self.callback, False, _("Operation cancelled by user."))
                return

            is_unmounted, message = Utility.umount_warn_on_busy(source_path)
            if not is_unmounted:
                GLib.idle_add(self.please_wait_popup.destroy)
                GLib.idle_add(self.callback, False, message)
                return

            if self.is_stop_requested():
                GLib.idle_add(self.callback, False, _("Operation cancelled by user."))
                return

            mount_cmd_list = ["mount", source_path, destination_path]
            process, flat_command_string, failed_message = Utility.interruptable_run(
                "Mounting selected partition: ",
                mount_cmd_list,
                use_c_locale=False,
                is_shutdown_fn=self.is_stop_requested,
            )
            if process.returncode != 0:
                GLib.idle_add(self.please_wait_popup.destroy)
                GLib.idle_add(self.callback, False, failed_message)
                return
            else:
                GLib.idle_add(self.please_wait_popup.destroy)
                GLib.idle_add(self.callback, True, "", destination_path)
        except Exception:
            tb = traceback.format_exc()
            print(tb)
            GLib.idle_add(self.please_wait_popup.destroy)
            GLib.idle_add(self.callback, False, "Error mounting folder: " + tb)
