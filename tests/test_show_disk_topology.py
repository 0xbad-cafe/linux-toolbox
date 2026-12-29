#!/usr/bin/env python3
"""Tests for show-disk-topology.py (required before promotion to linux-toolbox)."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "show-disk-topology.py"

_REQUIRED = (
    "ssh_hostname",
    "ensure_host_resolvable",
    "parse_lsblk_json",
    "parse_pvs_output",
    "parse_last_mount_output",
    "parse_disk_inventory",
    "assess_disk",
    "assess_partition",
    "candidate_disks",
    "free_disks",
    "used_disks",
    "select_disks",
    "format_disk_report",
    "fmt_bytes",
    "parse_args",
    "main",
)

# Minimal sap-1-like tree: boot/efi free-ish, root mounted, LVM PV with VG.
_LSBLK_SAMPLE = {
    "blockdevices": [
        {
            "name": "loop0",
            "path": "/dev/loop0",
            "size": 1024,
            "type": "loop",
        },
        {
            "name": "nvme0n1",
            "path": "/dev/nvme0n1",
            "size": 512110190592,
            "type": "disk",
            "model": "SAMSUNG MZQL",
            "tran": "nvme",
            "rota": False,
            "rm": False,
            "pttype": "gpt",
            "children": [
                {
                    "name": "nvme0n1p1",
                    "path": "/dev/nvme0n1p1",
                    "size": 1127219200,
                    "type": "part",
                    "fstype": "vfat",
                    "mountpoint": "/boot/efi",
                    "pttype": None,
                },
                {
                    "name": "nvme0n1p2",
                    "path": "/dev/nvme0n1p2",
                    "size": 2147483648,
                    "type": "part",
                    "fstype": "ext4",
                    "mountpoint": "/boot",
                },
                {
                    "name": "nvme0n1p3",
                    "path": "/dev/nvme0n1p3",
                    "size": 53687091200,
                    "type": "part",
                    "fstype": "ext4",
                    "mountpoint": "/",
                },
                {
                    "name": "nvme0n1p5",
                    "path": "/dev/nvme0n1p5",
                    "size": 460481822720,
                    "type": "part",
                    "fstype": "LVM2_member",
                    "mountpoint": None,
                    "children": [
                        {
                            "name": "ahvstorage-data",
                            "path": "/dev/mapper/ahvstorage-data",
                            "size": 460481822720,
                            "type": "lvm",
                            "fstype": "xfs",
                            "mountpoint": "/var/lib/ahv",
                        }
                    ],
                },
            ],
        },
        {
            "name": "nvme1n1",
            "path": "/dev/nvme1n1",
            "size": 1920383410176,
            "type": "disk",
            "model": "SAMSUNG MZQL",
            "tran": "nvme",
            "rota": False,
            "rm": False,
            "pttype": None,
            "fstype": None,
            "mountpoint": None,
            "children": [],
        },
        {
            "name": "sda",
            "path": "/dev/sda",
            "size": 1000204886016,
            "type": "disk",
            "model": "ST1000",
            "tran": "sata",
            "rota": True,
            "rm": False,
            "pttype": "gpt",
            "children": [
                {
                    "name": "sda1",
                    "path": "/dev/sda1",
                    "size": 1000203147264,
                    "type": "part",
                    "fstype": "ext4",
                    "mountpoint": None,
                }
            ],
        },
    ]
}

_INVENTORY_DUMP = f"""\
===LSBLK===
{json.dumps(_LSBLK_SAMPLE)}
===PVS===
/dev/nvme0n1p5|ahvstorage|428.80g|0
===LASTMOUNT===
DEV /dev/sda1 FSTYPE ext4 TIME 2024-01-15 12:00:00 ON /mnt/old
"""


def load_show_disk_topology():
    """Load hyphenated show-disk-topology.py as a module."""
    name = "show_disk_topology"
    if name in sys.modules and hasattr(sys.modules[name], "parse_lsblk_json"):
        return sys.modules[name]
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    mod.__spec__ = spec
    mod.__file__ = str(SCRIPT)
    spec.loader.exec_module(mod)
    return mod


class TestShowDiskTopologyAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_show_disk_topology()

    def test_required_symbols(self) -> None:
        for name in _REQUIRED:
            self.assertTrue(hasattr(self.mod, name), f"missing {name}")
            self.assertTrue(callable(getattr(self.mod, name)), name)

    def test_script_is_executable_file(self) -> None:
        self.assertTrue(SCRIPT.is_file())
        self.assertTrue(SCRIPT.stat().st_mode & 0o111)


class TestHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_show_disk_topology()

    def test_ssh_hostname(self) -> None:
        self.assertEqual(self.mod.ssh_hostname("sap-1-host"), "sap-1-host")
        self.assertEqual(self.mod.ssh_hostname("gary@sap-1-host"), "sap-1-host")
        self.assertEqual(self.mod.ssh_hostname("user@[2001:db8::1]"), "2001:db8::1")

    def test_fmt_bytes(self) -> None:
        self.assertEqual(self.mod.fmt_bytes(0), "0 B")
        self.assertEqual(self.mod.fmt_bytes(1024), "1.0 KiB")
        self.assertIn("GiB", self.mod.fmt_bytes(460481822720))

    def test_parse_dm_lvm_name(self) -> None:
        self.assertEqual(
            self.mod._parse_dm_lvm_name("ahvstorage-data"),
            ("ahvstorage", "data"),
        )
        self.assertEqual(
            self.mod._parse_dm_lvm_name("ubuntu--vg-ubuntu--lv"),
            ("ubuntu-vg", "ubuntu-lv"),
        )
        self.assertIsNone(self.mod._parse_dm_lvm_name("nodash"))


class TestParsers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_show_disk_topology()

    def test_parse_lsblk_json(self) -> None:
        devices = self.mod.parse_lsblk_json(json.dumps(_LSBLK_SAMPLE))
        names = [d.name for d in devices]
        self.assertIn("nvme0n1", names)
        self.assertIn("nvme1n1", names)
        self.assertIn("sda", names)
        nvme = next(d for d in devices if d.name == "nvme0n1")
        self.assertEqual(nvme.pttype, "gpt")
        self.assertEqual(len(nvme.children), 4)
        p5 = next(c for c in nvme.children if c.name == "nvme0n1p5")
        self.assertEqual((p5.fstype or "").lower(), "lvm2_member")
        self.assertEqual(p5.children[0].type, "lvm")

    def test_parse_pvs_output(self) -> None:
        pvs = self.mod.parse_pvs_output(
            "/dev/nvme0n1p5|ahvstorage|428.80g|0\n"
            "/dev/sdb1||100g|100g\n"
            "NO_LVM\n"
        )
        self.assertEqual(len(pvs), 2)
        self.assertEqual(pvs[0].name, "/dev/nvme0n1p5")
        self.assertEqual(pvs[0].vg, "ahvstorage")
        self.assertIsNone(pvs[1].vg)

    def test_parse_pvs_unavailable(self) -> None:
        self.assertEqual(self.mod.parse_pvs_output("PVS_UNAVAILABLE\n"), [])

    def test_parse_last_mount_output(self) -> None:
        mounts = self.mod.parse_last_mount_output(
            "DEV /dev/sda1 FSTYPE ext4 TIME 2024-01-15 12:00:00 ON /mnt/old\n"
            "DEV /dev/sdb1 FSTYPE xfs TIME ? ON ?\n"
            "noise\n"
        )
        self.assertEqual(len(mounts), 2)
        self.assertEqual(mounts[0].device, "/dev/sda1")
        self.assertEqual(mounts[0].last_mounted_on, "/mnt/old")
        self.assertIsNone(mounts[1].last_mount_time)
        self.assertIsNone(mounts[1].last_mounted_on)

    def test_parse_disk_inventory(self) -> None:
        inv = self.mod.parse_disk_inventory(_INVENTORY_DUMP)
        self.assertTrue(inv.lsblk_available)
        self.assertTrue(inv.lvm_available)
        self.assertEqual(len(inv.pvs), 1)
        self.assertEqual(inv.pvs[0].vg, "ahvstorage")
        self.assertEqual(len(inv.last_mounts), 1)


class TestAssessmentAndFilters(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_show_disk_topology()
        cls.inv = cls.mod.parse_disk_inventory(_INVENTORY_DUMP)

    def test_candidate_skips_loop(self) -> None:
        names = [a.disk.name for a in self.mod.candidate_disks(self.inv)]
        self.assertNotIn("loop0", names)
        self.assertEqual(set(names), {"nvme0n1", "nvme1n1", "sda"})

    def test_lvm_pv_disposition_includes_vg(self) -> None:
        nvme = next(d for d in self.inv.devices if d.name == "nvme0n1")
        assessment = self.mod.assess_disk(nvme, self.inv.pvs, self.inv.last_mounts)
        self.assertFalse(assessment.is_free)
        self.assertIn("ahvstorage", assessment.lvm_vgs)
        p5 = next(p for p in assessment.partitions if p.device.name == "nvme0n1p5")
        self.assertIn("ahvstorage", p5.disposition)
        self.assertIn("LVM PV in VG", p5.disposition)

    def test_vg_fallback_from_lsblk_when_pvs_empty(self) -> None:
        nvme = next(d for d in self.inv.devices if d.name == "nvme0n1")
        assessment = self.mod.assess_disk(nvme, [], self.inv.last_mounts)
        p5 = next(p for p in assessment.partitions if p.device.name == "nvme0n1p5")
        self.assertIn("ahvstorage", p5.disposition)
        self.assertIn("LVM PV in VG", p5.disposition)

    def test_empty_disk_is_free(self) -> None:
        bare = next(d for d in self.inv.devices if d.name == "nvme1n1")
        assessment = self.mod.assess_disk(bare, self.inv.pvs, self.inv.last_mounts)
        self.assertTrue(assessment.is_free)
        self.assertFalse(assessment.is_used)

    def test_unmounted_filesystem_counts_as_free(self) -> None:
        """DECISIONS: unmounted fs alone is free — not shown under --used."""
        sda = next(d for d in self.inv.devices if d.name == "sda")
        assessment = self.mod.assess_disk(sda, self.inv.pvs, self.inv.last_mounts)
        self.assertTrue(assessment.is_free)
        self.assertTrue(assessment.has_filesystem)
        self.assertIn("ext4", assessment.filesystem_types)

    def test_select_modes(self) -> None:
        all_disks = self.mod.select_disks(self.inv, "all")
        free = self.mod.select_disks(self.inv, "free")
        used = self.mod.select_disks(self.inv, "used")
        self.assertEqual(len(all_disks), 3)
        free_names = {a.disk.name for a in free}
        used_names = {a.disk.name for a in used}
        self.assertEqual(free_names, {"nvme1n1", "sda"})
        self.assertEqual(used_names, {"nvme0n1"})
        self.assertTrue(free_names.isdisjoint(used_names))


class TestReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_show_disk_topology()
        cls.inv = cls.mod.parse_disk_inventory(_INVENTORY_DUMP)
        cls.ansi = cls.mod.Ansi(enabled=False)

    def test_report_used_shows_vg_on_partition_row(self) -> None:
        text = self.mod.format_disk_report(
            self.inv, self.ansi, mode="used", host="sap-1-host"
        )
        self.assertIn("Host: sap-1-host", text)
        self.assertIn("Used disks", text)
        self.assertIn("nvme0n1p5", text)
        self.assertIn("LVM PV in VG ahvstorage", text)
        self.assertNotIn("nvme1n1", text)
        self.assertNotIn("/dev/sda", text)

    def test_report_free_includes_unmounted_fs_disk(self) -> None:
        text = self.mod.format_disk_report(self.inv, self.ansi, mode="free")
        self.assertIn("Free disks", text)
        self.assertIn("nvme1n1", text)
        self.assertIn("/dev/sda", text)
        self.assertNotIn("nvme0n1p5", text)


class TestArgsAndMain(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_show_disk_topology()

    def test_parse_args_defaults(self) -> None:
        args = self.mod.parse_args([])
        self.assertIsNone(args.host)
        self.assertEqual(args.mode, "all")
        self.assertFalse(args.no_color)

    def test_parse_args_used_and_host(self) -> None:
        args = self.mod.parse_args(["-u", "sap-1-host"])
        self.assertEqual(args.mode, "used")
        self.assertEqual(args.host, "sap-1-host")

    def test_parse_args_free_no_color(self) -> None:
        args = self.mod.parse_args(["--free", "--no-color"])
        self.assertEqual(args.mode, "free")
        self.assertTrue(args.no_color)

    def test_remote_unresolvable_host(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            self.mod.main(["this-host-should-not-resolve.invalid"])
        self.assertIn("cannot be resolved", str(cm.exception))

    def test_main_prints_report_with_mocked_inventory(self) -> None:
        inv = self.mod.parse_disk_inventory(_INVENTORY_DUMP)
        with mock.patch.object(self.mod, "fetch_disk_inventory", return_value=inv):
            with mock.patch("builtins.print") as printed:
                self.mod.main(["--no-color", "-u"])
        self.assertTrue(printed.called)
        report = printed.call_args[0][0]
        self.assertIn("LVM PV in VG ahvstorage", report)


if __name__ == "__main__":
    unittest.main()
