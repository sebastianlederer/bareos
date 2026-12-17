#!/usr/bin/python3
# BAREOS - Backup Archiving REcovery Open Sourced
#
# Copyright (C) 2026-2026 Bareos GmbH & Co. KG
#
# This program is Free Software; you can redistribute it and/or
# modify it under the terms of version three of the GNU Affero General Public
# License as published by the Free Software Foundation, which is
# listed in the file LICENSE.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA
# 02110-1301, USA.

import sys
import os
import fcntl
import logging
import asyncio
import signal
import json
import subprocess
import nbd
import qemu.qmp

import proxmox_qmp_nbd

logger = logging.getLogger(__name__)

lockfile = "/var/lib/bareos/bqmp.state"

CMD_BACKUP = 1
CMD_INCR = 2
CMD_RESTORE = 3
CMD_CLEANUP = 4
CMD_RESET = 5
CMD_TOIMAGE = 6

unclean_shutdown = False


def get_disk_name(name):
    if name.startswith("drive-"):
        return name[len("drive-") :]
    else:
        return name


def get_node_name(name):
    drive_names = ["scsi", "virtio", "ide", "sata", "efidisk"]
    for n in drive_names:
        if name.startswith(n):
            return "drive-" + name

    return name


def get_disk_spec(devicename):
    parts = devicename.split(":")
    if len(parts) < 2:
        raise Exception("size spec for disk required")
    if not parts[1].isdigit():
        raise Exception("invalid disk size spec")
    size = int(parts[1])
    diskname = parts[0]
    return (diskname, size)


def guess_disk_driver(name):
    if name.startswith("scsi"):
        return "scsi-hd"
    return "dontknow"


def get_backup_target(name):
    return "bqmp-" + name


def get_restore_target(name):
    return "bqmp-" + name


def get_nbd_export_name(name):
    return "bqmp-" + name


def get_snap_node(name):
    return "bqmp-snap-" + name


def get_snap_export_name(name):
    return "bqmp-snap-" + name


def get_snap_path(uid, name, path):
    return f"{path}/bqmp-{uid}-{name}.qcow2"


def get_cbw_node(name):
    return f"bqmp-cbw-{name}"


def get_snap_access_node(name):
    return f"bqmp-snac-{name}"


def get_bitmap_name(timestamp):
    if timestamp is None:
        return "none"
    else:
        return f"bqmp-{timestamp}"


def create_snapshot_image(uid, name, path, size):
    file = get_snap_path(uid, name, path)
    args = ["/usr/bin/qemu-img", "create", "-f", "qcow2", file, str(size)]
    p = subprocess.run(args, capture_output=True)
    if p.returncode == 0:
        return file
    else:
        raise Exception(f"failed to create snapshot image: {p.stdout} ({p.returncode})")


class VirtualDisk:
    def __init__(self):
        self.disk_name = None
        self.upper_node = None
        self.lower_node = None
        self.size = 0
        self.has_bitmap = False
        self.is_consistent = False
        self.bitmaps = []
        self.backing_file = None
        self.requires_full = False

    def parse_json(self, r, last_ts):
        nodename = r["node-name"]
        self.upper_node = nodename

        if "size" in r:
            self.size = r["size"]
        if "file" in r:
            self.backing_file = r["file"]
            if self.backing_file.startswith("json:"):
                self.backing_file = None
        if "children" in r:
            children = r["children"]
            if len(children) == 1:
                child = children[0]
                if "node-name" in child:
                    self.lower_node = child["node-name"]
        if "dirty-bitmaps" in r:
            bitmap = None
            self.bitmaps = r["dirty-bitmaps"]
            for b in self.bitmaps:
                if "name" in b:
                    if b["name"] == get_bitmap_name(last_ts):
                        bitmap = b
                        self.has_bitmap = True
                        break
                else:
                    log("no name field in bitmap: " + str(b))
            if bitmap is not None:
                self.is_consistent = True
                if "inconsistent" in bitmap:
                    if bitmap["inconsistent"] == True:
                        self.is_consistent = False

        if "image" in r:
            self.size = r["image"]["virtual-size"]

        self.disk_name = get_disk_name(nodename)

    def __str__(self):
        return (
            f"<(VirtualDisk) {self.disk_name},{self.upper_node},{self.lower_node},"
            f"{self.size},{self.backing_file},{self.has_bitmap},{self.is_consistent}>"
        )

    def __repr__(self):
        return self.__str__()


class BQMPFacade:

    def __init__(
        self, incremental, selected_disks, snapshot_path, new_ts, last_ts,
        qmp_socket, qga_socket=None, debug=False
    ):
        self.qmp_socket = qmp_socket
        self.qga_socket = qga_socket
        self.debug = debug
        self.qmp = None
        self.qmpga = None
        self.qmp = qemu.qmp.QMPClient("bqmp")
        self.nbd_ipaddr = "127.0.0.1"
        self.nbd_port = "10789"
        self.quiesce = True
        self.incremental = incremental
        self.selected_disks = selected_disks
        self.virtual_disks = {}
        self.snapshot_path = snapshot_path
        self.new_ts =  new_ts
        self.last_ts = last_ts
        self.terminating = False
        self.shutdown_event = asyncio.Event()

        if self.qga_socket == "none":
            self.qga_socket = None

    async def connect(self):
        await self.qmp.connect(self.qmp_socket)

    async def connect_ga(self):
        if self.qga_socket is None:
            return
        self.qmpga = qemu.qmp.QMPClient("bqmp-ga")
        self.qmpga.await_greeting = False
        self.qmpga.negotiate = False
        await self.qmpga.connect(self.qga_socket)

    async def disconnect(self):
        if self.qmpga is not None:
            await self.qmpga.disconnect()
        await self.qmp.disconnect()

    async def qmp_execute(self, cmd, args={}):
        if self.debug:
            print("qmp_execute ", cmd, args)
        result = await self.qmp.execute(cmd, args)
        if self.debug:
            print(" result: ", result)
        return result

    async def freeze_guest(self):
        if self.qmpga is None:
            return {}
        return await self.qmpga.execute("guest-fsfreeze-freeze", {})

    async def thaw_guest(self):
        if self.qmpga is None:
            return {}
        return await self.qmpga.execute("guest-fsfreeze-thaw", {})

    async def add_snapshot_image(self, vdisk):
        path = create_snapshot_image(
            self.nbd_port, vdisk.disk_name, self.snapshot_path, vdisk.size
        )
        snap_node = get_snap_node(vdisk.disk_name)
        return await self.qmp_execute(
            "blockdev-add",
            {
                "driver": "qcow2",
                "node-name": snap_node,
                "file": {
                    "driver": "file",
                    "filename": path,
                    "aio": "io_uring",
                    "cache": {"direct": True, "no-flush": True},
                },
                "discard": "ignore",
                "cache": {"direct": True, "no-flush": True},
            },
        )

    async def remove_snapshot_image(self, vdisk):
        await self.qmp_execute(
            "blockdev-del", {"node-name": get_snap_node(vdisk.disk_name)}
        )
        os.unlink(get_snap_path(self.nbd_port, vdisk.disk_name, self.snapshot_path))

    def _add_snap_action(self, vdisk, actions, incremental=False):
        # The last bitmap tracks all changes since the last completed
        # backup. It will be disabled  at the start of the backup so
        # that it does not track the changes that occur while the backup
        # is running.
        # The new bitmap will track all changes since the start
        # of this backup.
        # The new bitmap was already created in setup_bitmap(),
        # so we clear it here inside the transaction.
        new_bitmap_name = get_bitmap_name(self.new_ts)
        last_bitmap_name = get_bitmap_name(self.last_ts)

        actions.append(
            {
                "type": "block-dirty-bitmap-clear",
                "data": {"node": vdisk.lower_node, "name": new_bitmap_name},
            }
        )

        if incremental:
            actions.append(
                {
                    "type": "block-dirty-bitmap-disable",
                    "data": {"node": vdisk.lower_node, "name": last_bitmap_name},
                }
            )

        actions.append(
            {
                "type": "blockdev-backup",
                "data": {
                    "device": vdisk.upper_node,
                    "target": get_snap_node(vdisk.disk_name),
                    "sync": "none",
                    "job-id": get_snap_node(vdisk.disk_name),
                    "on-cbw-error": "break-snapshot",
                    "on-target-error": "report",
                    "filter-node-name": get_cbw_node(vdisk.disk_name),
                    "auto-dismiss": False,
                },
            }
        )

    async def add_snapshot_export(self, vdisk):
        new_bitmap_name = get_bitmap_name(self.new_ts)
        last_bitmap_name = get_bitmap_name(self.last_ts)
        await self.qmp_execute(
            "blockdev-add",
            {
                "driver": "snapshot-access",
                "node-name": get_snap_access_node(vdisk.disk_name),
                "file": get_cbw_node(vdisk.disk_name),
            },
        )

        args = {
                "id": get_snap_access_node(vdisk.disk_name),
                "type": "nbd",
                "node-name": get_snap_access_node(vdisk.disk_name),
                "name": get_snap_node(vdisk.disk_name),
                "writable": False
            }

        if self.incremental:
            args["bitmaps"] = [{"node": vdisk.lower_node,
                                "name": last_bitmap_name}]

        await self.qmp_execute("block-export-add", args)

    async def remove_snapshot_export(self, devicename):
        try:
            await self.qmp_execute(
                "block-export-del", {"id": get_snap_access_node(devicename)}
            )
        except:
            pass
        await self.qmp.execute(
            "blockdev-del", {"node-name": get_snap_access_node(devicename)}
        )

    async def cancel_snapshot_backup(self, devicename):
        await self.qmp_execute(
            "block-job-cancel", {"device": get_snap_node(devicename)}
        )

    async def rollback_bitmap(self, vdisk):
        new_bitmap_name = get_bitmap_name(self.new_ts)
        last_bitmap_name = get_bitmap_name(self.last_ts)
        if True or debug:
            log(f"rolling back dirty block bitmap on {vdisk.disk_name}")
        if not self.incremental:
            args = {
                "actions": [
                    {
                        "type": "block-dirty-bitmap-remove",
                        "data": {"node": vdisk.lower_node, "name": new_bitmap_name},
                    },
                ]
            }
        else:
            args = {
                "actions": [
                    {
                        "type": "block-dirty-bitmap-merge",
                        "data": {
                            "node": vdisk.lower_node,
                            "target": last_bitmap_name,
                            "bitmaps": [new_bitmap_name],
                        },
                    },
                    {
                        "type": "block-dirty-bitmap-enable",
                        "data": {"node": vdisk.lower_node, "name": last_bitmap_name},
                    },
                    {
                        "type": "block-dirty-bitmap-remove",
                        "data": {"node": vdisk.lower_node, "name": new_bitmap_name},
                    },
                ]
            }
        await self.qmp_execute("transaction", args)

    async def finalize_bitmaps(self, vdisk):
        # With the new bitmap naming scheme,
        # we do not merge bitmaps, we just remove the old
        # bitmap.

        # Nothing to be done for full backups, we
        # just leave the new bitmap active, all other
        # bitmaps have already been deleted.
        if not self.incremental:
            return

        if True or debug:
            log(f"committing dirty block bitmap on {vdisk.disk_name}")

        new_bitmap_name = get_bitmap_name(self.new_ts)
        last_bitmap_name = get_bitmap_name(self.last_ts)
        args = {
            "actions": [
                {
                    "type": "block-dirty-bitmap-remove",
                    "data": {"node": vdisk.lower_node, "name": last_bitmap_name},
                },
            ]
        }
        await self.qmp_execute("transaction", args)

    async def start_snapshot_backup(self, incremental=False):
        args = {"actions": []}

        for diskname in self.selected_disks:
            vdisk = self.virtual_disks[diskname]
            if not incremental:
                await self.remove_bitmaps(vdisk)
            await self.add_snapshot_image(vdisk)
            await self.setup_bitmap(vdisk)
            self._add_snap_action(vdisk, args["actions"], incremental)

        if self.debug:
            print("start_snapshot_backup args:", args)

        await self.freeze_guest()
        try:
            result = await self.qmp.execute("transaction", args)
            if self.debug:
                print("start_snapshot_backup result:", result)
        finally:
            await self.thaw_guest()

    async def pull_snapshot_blocks(self, backing_store, incremental=False):
        await self.start_nbd_server()

        index = 0
        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            await self.add_snapshot_export(vdisk)
            export = (get_snap_export_name(vdisk.disk_name), vdisk.size)
            nbd_addr = ("127.0.0.1", self.nbd_port)
            if incremental and vdisk.requires_full:
                self._warn_full_disk_fallback(vdisk)
            disk_incremental = incremental and not vdisk.requires_full
            await proxmox_qmp_nbd.read_nbd_image(
                index,
                export,
                nbd_addr,
                get_bitmap_name(self.last_ts),
                backing_store,
                self.listener,
                self.shutdown_event,
                disk_incremental,
            )
            index += 1

    @staticmethod
    def _warn_full_disk_fallback(vdisk):
        # Backup job status receives FD errors, but not FD warning counts.
        print(
            f"ERROR: Disk {vdisk.disk_name} has no usable dirty bitmap; "
            "this Incremental backup will back up the full disk.\n",
            file=sys.stderr,
        )

    async def end_snapshot_backup(self):
        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            await self.cancel_snapshot_backup(vdisk.disk_name)
        await self.wait_snapshot_jobs()
        await asyncio.sleep(3)
        # stopping the nbd server removes all exports, so we
        # don't need to call remove_snapshot_export()
        await self.stop_nbd_server()
        try:
            await self.stop_nbd_server()
        except qemu.qmp.qmp_client.ExecuteError:
            # ignore error here as the nbd server might
            # have already been shut down by the
            # signal cleanup handler
            pass

        # no transaction
        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            # delete blockdev
            await self.remove_snapshot_image(vdisk)

        # transaction?
        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            await self.finalize_bitmaps(vdisk)

    async def abort_snapshot_backup(self):
        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            try:
                await self.cancel_snapshot_backup(vdisk.disk_name)
            except:
                # ignore error here so we can
                # try to process the other vdisks
                pass
        await self.wait_snapshot_jobs()

        # stopping the nbd server removes all exports
        try:
            await self.stop_nbd_server()
        except qemu.qmp.qmp_client.ExecuteError:
            pass

        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            # await self.remove_snapshot_export(vdisk.disk_name)
            # delete blockdev
            try:
                await self.remove_snapshot_image(vdisk)
            except qemu.qmp.qmp_client.ExecuteError:
                pass

        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            try:
                await self.rollback_bitmap(vdisk)
            except qemu.qmp.qmp_client.ExecuteError:
                pass

    async def check_snapshot_jobs(self):
        job_info = await self.qmp_execute("query-block-jobs")
        if job_info is None or len(job_info) == 0:
            return
        snap_job_names = [get_snap_node(n) for n in self.selected_disks]
        wanted_jobs = [job for job in job_info if job["device"] in snap_job_names]
        for job in wanted_jobs:
            if "error" in job:
                dev = job["device"]
                msg = job["error"]
                raise Exception(f"qemu block job {dev} failed: {msg}")

    async def wait_snapshot_jobs(self):
        while True:
            job_info = await self.qmp_execute("query-block-jobs")
            if job_info is None or len(job_info) == 0:
                break

            snap_job_names = [get_snap_node(n) for n in self.selected_disks]
            wanted_jobs = [job for job in job_info if job["device"] in snap_job_names]
            if len(wanted_jobs) == 0:
                break

            for job in wanted_jobs:
                if job["status"] == "concluded":
                    await self.qmp_execute("job-dismiss", {"id": job["device"]})
            await asyncio.sleep(1)

    async def cancel_backup_job(self, force=False):
        self.terminating = True
        job_info = await self.qmp_execute("query-block-jobs")
        if job_info is None or len(job_info) == 0:
            return
        wanted_job = [job for job in job_info if job["device"].startswith("backup-")]
        for j in wanted_job:
            await self.qmp_execute(
                "block-job-cancel", {"device": j["device"], "force": force}
            )

    async def create_nbd_target(self, name):
        if self.debug:
            print("create_nbd_target name", name)

        result = await self.qmp_execute(
            "blockdev-add",
            {
                "driver": "nbd",
                "node-name": get_backup_target(name),
                "export": get_nbd_export_name(name),
                "server": {
                    "type": "inet",
                    "host": "127.0.0.1",
                    "port": self.nbd_port,
                },
            },
        )

    async def destroy_nbd_target(self, name):
        result = await self.qmp_execute("blockdev-del", {"node-name": name})

    def get_virtual_node(self, diskname):
        return self.virtual_disks[diskname]

    def get_virtual_disk(self, nodename):
        return self.virtual_disks[get_disk_name(nodename)]

    async def add_bitmap(self, nodename, persistent):
        bitmap_name = get_bitmap_name(self.new_ts)
        result = await self.qmp_execute(
            "block-dirty-bitmap-add",
            {"node": nodename, "name": bitmap_name, "persistent": persistent},
        )

    async def setup_bitmap(self, disk):
        lower_disk = self.get_virtual_node(disk.lower_node)
        if lower_disk.has_bitmap and not lower_disk.is_consistent:
            await self.remove_bitmaps(disk)
            lower_disk.has_bitmap = False
            disk.requires_full = True
            if self.debug:
                print(f"{disk.disk_name} has inconsistent bitmap, removing it")
        if not lower_disk.has_bitmap:
            if self.debug:
                print(f"{disk.disk_name} has no bitmap, adding it")
            disk.requires_full = True

        # we always add the new bitmap
        try:
            await self.add_bitmap(disk.lower_node, True)
        except qemu.qmp.qmp_client.ExecuteError as e:
            if str(e).endswith("Operation not supported"):
                if self.debug:
                    print(str(e))
                await self.add_bitmap(disk.lower_node, False)
            else:
                raise e

    async def remove_bitmaps(self, vdisk):
        lower_node = vdisk.lower_node
        vdisk = self.get_virtual_node(vdisk.lower_node)
        bitmap_names = [b["name"] for b in vdisk.bitmaps if b["name"].startswith("bqmp")]
        if self.debug:
            print("bitmaps to remove:", bitmap_names)

        for bitmap_name in bitmap_names:
            result = await self.qmp_execute(
                "block-dirty-bitmap-remove", {"node": lower_node, "name": bitmap_name}
            )

    async def clear_bitmap(self, nodename):
        bitmap_name = get_bitmap_name(self.new_ts)
        result = await self.qmp_execute(
            "block-dirty-bitmap-clear", {"node": nodename, "name": bitmap_name }
        )

    async def remove_temp_bitmap(self, nodename):
        result = await self.qmp_execute(
            "block-dirty-bitmap-remove", {"node": nodename, "name": "bqmp-bitmap-tmp"}
        )

    async def add_restore_export(self, name, nodename):
        result = await self.qmp_execute(
            "block-export-add",
            {
                "type": "nbd",
                "id": get_restore_target(name),
                "node-name": nodename,
                "name": get_restore_target(name),
                "writable": True,
            },
        )

    async def delete_restore_export(self, name):
        result = await self.qmp_execute(
            "block-export-del", {"id": get_restore_target(name)}
        )

    async def start_nbd_server(self):
        result = await self.qmp_execute(
            "nbd-server-start",
            {
                "addr": {
                    "type": "inet",
                    "data": {"host": "127.0.0.1", "port": self.nbd_port},
                }
            },
        )

    async def stop_nbd_server(self):
        return await self.qmp_execute("nbd-server-stop")

    async def pause_vm(self):
        return await self.qmp_execute("stop")

    async def continue_vm(self):
        return await self.qmp_execute("cont")

    async def reset_vm(self):
        return await self.qmp_execute("quit")

    async def show_nodes(self):
        result = await self.qmp.execute("query-named-block-nodes", {})
        print(json.dumps(result, indent=2))

    async def find_drive_node(self, name):
        await self.query_virtual_disks()

        diskname = get_disk_name(name)
        if diskname not in self.virtual_disks:
            return (None, 0)

        vdisk = self.virtual_disks[diskname]

        if self.debug:
            print(name, "is", vdisk.lower_node, vdisk.size)

        return (vdisk.lower_node, vdisk.size)

    async def validate_dirty_bitmaps(self, lower_nodes):
        has_bitmap = True
        is_consistent = True
        for n in lower_nodes:
            disk = self.get_virtual_node(n)
            if not disk.has_bitmap:
                has_bitmap = False
            else:
                if not disk.is_consistent:
                    is_consistent = False

        return is_consistent

    async def query_virtual_disks(self, force=False, strict=True):
        if not force and len(self.virtual_disks) > 0:
            return

        result = await self.qmp.execute("query-named-block-nodes")
        self.virtual_disks = {}
        for r in result:
            if "node-name" in r:
                vdisk = VirtualDisk()
                vdisk.parse_json(r, self.last_ts)
                self.virtual_disks[vdisk.disk_name] = vdisk
                if strict:
                    self.check_bitmap_sequence(vdisk)

    def check_bitmap_sequence(self, vdisk):
        bqmp_bitmaps = [ b for b in vdisk.bitmaps if b["name"].startswith("bqmp") ]
        if len(bqmp_bitmaps) == 0:
            return
        if len(bqmp_bitmaps) > 1:
            raise Exception("invalid dirty block bitmap sequence, please run a Full backup")
        for b in bqmp_bitmaps:
            if b["name"] != get_bitmap_name(self.last_ts):
                raise Exception("invalid dirty block bitmap sequence, please run a Full backup")

    async def test_query_block(self):
        result = await self.qmp.execute("query-block", {})
        print(json.dumps(result, indent=2))

    async def test_query_nodes(self):
        result = await self.qmp.execute("query-named-block-nodes", {})
        print(json.dumps(result, indent=2))

    async def test_query_jobs(self):
        result = await self.qmp_execute("query-jobs", {})

    async def test_query_exports(self):
        result = await self.qmp_execute("query-block-exports", {})

    async def test_query_bitmaps(self, lower_nodes):
        has_bitmaps, is_consistent = await self.query_dirty_bitmaps(lower_nodes)
        print(f"has_bitmaps: {has_bitmaps} is_consistent: {is_consistent}")

    async def run_snapshot_backup(self, store_path, new_ts, last_ts,
        incremental=False):
        self.listener = qemu.qmp.EventListener(
            (
                "BLOCK_JOB_COMPLETED",
                "BLOCK_JOB_CANCELLED",
                "BLOCK_JOB_ERROR",
                "BLOCK_IO_ERROR",
            )
        )
        self.qmp.register_listener(self.listener)

        backing_store = None
        exports = []
        for d in self.selected_disks:
            vdisk = self.virtual_disks[d]
            exports.append((get_snap_export_name(vdisk.disk_name), vdisk.size))

        if store_path is None or store_path == "-":
            backing_store = proxmox_qmp_nbd.StdoutBackingStore(exports)
        else:
            backing_store = proxmox_qmp_nbd.BackingStore(store_path, exports)
        if not incremental:
            backing_store.zap()

        backing_store.next()
        try:
            await self.start_snapshot_backup(incremental)
            await self.pull_snapshot_blocks(backing_store, incremental)
            await self.check_snapshot_jobs()
            if self.shutdown_event.is_set():
                await self.abort_snapshot_backup()
            else:
                await self.end_snapshot_backup()
        except Exception as e:
            await self.abort_snapshot_backup()
            raise e
        finally:
            self.qmp.remove_listener(self.listener)
            backing_store.close()


def imgrestore_handler(file, offset, data, length):
    if data is not None:
        file.seek(offset)
        file.write(data)


def restore_to_images(store_path, devicenames, image_path, incr=False):
    backing_store = None
    img_targets = []
    img_files = []
    for d in devicenames:
        diskname, size = get_disk_spec(d)
        imgfile = os.path.join(image_path, diskname + ".raw")
        f = open(imgfile, "w+b")
        img_targets.append((f, size))
        img_files.append(f)

    if store_path is None or store_path == "-":
        backing_store = proxmox_qmp_nbd.StdinBackingStore(img_targets)
    else:
        backing_store = proxmox_qmp_nbd.BackingStore(store_path, img_targets)

    backing_store.next()
    backing_store.start_dump()
    backing_store.dump(img_files, imgrestore_handler)
    backing_store.close()

    for f, size in img_targets:
        f.truncate(size)
        f.close()


async def cleanup(bqmp):
    for name in bqmp.selected_disks:
        vdisk = bqmp.virtual_disks[name]
        try:
            await bqmp.destroy_nbd_target(get_backup_target(name))
        except:
            pass
        try:
            await bqmp.remove_snapshot_export(name)
        except:
            pass
        try:
            await bqmp.cancel_snapshot_backup(name)
        except:
            pass
        try:
            await bqmp.remove_snapshot_image(vdisk)
        except:
            pass
        try:
            await bqmp.remove_temp_bitmap(vdisk.upper_node)
        except:
            pass
    try:
        await bqmp.stop_nbd_server()
    except:
        pass


async def main(
    qmp_path, qga_path, devicenames, cmd, store_path, imgrestore_path, snapshot_path,
    new_ts, last_ts
):
    incremental = (cmd == CMD_INCR)

    debug = False
    if cmd == CMD_CLEANUP:
        debug = True

    if cmd == CMD_TOIMAGE:
        restore_to_images(store_path, devicenames, imgrestore_path)
        return

    if cmd == CMD_RESTORE:
        nbd_targets = []
        try:
            for d in devicenames:
                name, size = get_disk_spec(d)
                nbd_targets.append((get_restore_target(name), int(size)))
        except:
            raise Exception("invalid device spec")

        if imgrestore_path is None:
            raise Exception("no NBD port given")

        nbd_ipaddr = "127.0.0.1"
        nbd_restore_port = imgrestore_path
        proxmox_qmp_nbd.restore_to_nbd(
            store_path, nbd_targets, count, nbd_ipaddr, nbd_restore_port
        )
        return

    bqmp = BQMPFacade(incremental, devicenames, snapshot_path, new_ts, last_ts,
        qmp_path, qga_path, debug=debug)

    try:
        await bqmp.connect()
    except qemu.qmp.protocol.ConnectError as e:
        raise Exception(f"failed to connect to QMP socket at {qmp_path}")

    # stop nbd server if it is running
    try:
        await bqmp.stop_nbd_server()
    except:
        pass

    await bqmp.query_virtual_disks(strict=(cmd==CMD_INCR))

    if cmd in [CMD_CLEANUP, CMD_RESET]:
        await bqmp.test_query_block()
        await bqmp.check_snapshot_jobs()
        await bqmp.wait_snapshot_jobs()
        # await bqmp.test_query_nodes()
        await bqmp.test_query_jobs()
        if cmd == CMD_RESET:
            for name in devicenames:
                try:
                    await bqmp.remove_bitmaps(bqmp.get_virtual_disk(name))
                except:
                    pass
        await cleanup(bqmp)

    elif cmd in [CMD_BACKUP, CMD_INCR]:
        # doing a backup
        # cleanup in case of a previous unclean job shutdown
        await cleanup(bqmp)

        await bqmp.connect_ga()

        if imgrestore_path is None:
            raise Exception("no NBD port given")
        nbd_ipaddr = "127.0.0.1"
        nbd_port = imgrestore_path
        bqmp.nbd_port = nbd_port

        loop = asyncio.get_running_loop()
        for s in [signal.SIGINT, signal.SIGPIPE, signal.SIGTERM, signal.SIGALRM]:
            loop.add_signal_handler(s, signal_cleanup, s, loop, None, bqmp)
        await bqmp.run_snapshot_backup(store_path, new_ts, last_ts, incremental)
    else:
        logger.warn("internal error, invalid command")
    try:
        await bqmp.disconnect()
    except EOFError as e:
        pass


def signal_cleanup(signum, event_loop, server, bqmp):
    global unclean_shutdown
    unclean_shutdown = True

    if signum == signal.SIGALRM:
        log(f"bqmp: write backpressure threshold exceeded, shutting down")
    else:
        log(f"bqmp: signal {signum} received, shutting down")
    asyncio.create_task(async_cleanup(event_loop, server, bqmp))


async def async_cleanup(event_loop, server, bqmp):
    bqmp.shutdown_event.set()

    if bqmp is not None:
        await bqmp.cancel_backup_job()
        await asyncio.sleep(3)
        await bqmp.cancel_backup_job(force=True)
    if server is not None:
        await server.discard()
        server.task.cancel()
        try:
            await server.task
        except asyncio.CancelledError:
            pass


async def run_nbd_server(port, path, nbd_targets, incr):
    ipaddr = "127.0.0.1"
    backing_store = None

    if path is None or path == "-":
        backing_store = proxmox_qmp_nbd.StdoutBackingStore(nbd_targets)
    else:
        backing_store = proxmox_qmp_nbd.BackingStore(path, nbd_targets)
        if not incr:
            backing_store.zap()
    await backing_store.init_async()
    backing_store.next()

    server = proxmox_qmp_nbd.NbdServer(ipaddr, int(port), backing_store)
    task = server.create_task()

    loop = asyncio.get_running_loop()
    for s in [signal.SIGHUP, signal.SIGPIPE, signal.SIGTERM]:
        loop.add_signal_handler(s, signal_cleanup, s, loop, server, None)

    return server


async def main_wrapper(
    qmp_path, qga_path, devicenames, cmd, store_path, imgrestore_path, snapshot_path,
    new_ts, last_ts
):
    try:
        await main(
            qmp_path,
            qga_path,
            devicenames,
            cmd,
            store_path,
            imgrestore_path,
            snapshot_path,
            new_ts,
            last_ts
        )
    except Exception as e:
        raise e # for debugging
        log(str(e))
        sys.exit(3)


def log(msg):
    sys.stderr.write(msg)
    sys.stderr.write("\n")
    sys.stderr.flush()


if __name__ == "__main__":
    # logging.basicConfig(level=logging.DEBUG)

    if len(sys.argv) < 5:
        log("invalid arguments")
        sys.exit(1)
    command = sys.argv[1]
    qmp_path = sys.argv[2]
    qga_path = sys.argv[3]
    disks = sys.argv[4].split(",")
    store_path = None
    imgrestore_path = None
    snapshot_path = "/var/lib/bareos"
    last_ts = None
    new_ts = None

    if len(sys.argv) > 5:
        store_path = sys.argv[5]
    if len(sys.argv) > 6:
        imgrestore_path = sys.argv[6]
    if len(sys.argv) > 7:
        snapshot_path = sys.argv[7]
    if len(sys.argv) > 8:
        new_ts = sys.argv[8]
    if len(sys.argv) > 9:
        last_ts = sys.argv[9]

    if command == "restore":
        op = CMD_RESTORE
    elif command == "cleanup":
        op = CMD_CLEANUP
    elif command == "reset":
        op = CMD_RESET
    elif command == "incr":
        op = CMD_INCR
    elif command == "toimage":
        op = CMD_TOIMAGE
    elif command != "backup":
        log("invalid arguments")
        sys.exit(1)
    else:
        op = CMD_BACKUP

    if op in [CMD_BACKUP, CMD_INCR]:
        if (store_path is None or store_path == "-") and sys.stdout.isatty():
            log("no storage path given and stdout is a tty")
            sys.exit(2)

    count = 0
    asyncio.run(
        main_wrapper(
            qmp_path, qga_path, disks, op, store_path, imgrestore_path, snapshot_path,
            new_ts, last_ts
        )
    )
    if unclean_shutdown:
        sys.exit(4)
