#!/usr/bin/env python3
"""Private tests for show-hw-topology.py (not shipped to public linuxperf)."""

from __future__ import annotations

import importlib.util
import platform
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "show-hw-topology.py"

# Symbols that must remain importable — catches accidental deletions that
# py_compile alone will not (NameError only on the remote/local code path).
_REQUIRED = (
    "ssh_hostname",
    "require_linux_for_local",
    "ensure_host_resolvable",
    "parse_lscpu_output",
    "parse_memory_topology",
    "parse_dmidecode_memory",
    "_infer_channel_slot",
    "_parse_dmidecode_size",
    "_peak_bandwidth_mb_s",
    "assess_dimm_performance",
    "parse_args",
    "main",
)


def load_show_hw_topology():
    """Load hyphenated show-hw-topology.py as a module."""
    name = "show_hw_topology"
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    mod.__spec__ = spec
    mod.__file__ = str(SCRIPT)
    spec.loader.exec_module(mod)
    return mod


class TestShowHwTopologyAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.st = load_show_hw_topology()

    def test_required_symbols(self) -> None:
        for name in _REQUIRED:
            self.assertTrue(hasattr(self.st, name), f"missing {name}")
            self.assertTrue(callable(getattr(self.st, name)), name)

    def test_old_bandwidth_name_gone(self) -> None:
        self.assertFalse(hasattr(self.st, "_peak_bandwidth_mib_s"))


class TestParsers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.st = load_show_hw_topology()

    def test_parse_lscpu_output(self) -> None:
        raw = "# comment\n0,0,0,0\n1,0,0,0\n2,1,0,0\nbad\n0,0\nx,y,z\n"
        topo = self.st.parse_lscpu_output(raw)
        self.assertEqual(topo, {(0, 0): [0, 1], (0, 1): [2]})

    def test_parse_lscpu_empty(self) -> None:
        self.assertEqual(self.st.parse_lscpu_output(""), {})

    def test_ssh_hostname(self) -> None:
        self.assertEqual(self.st.ssh_hostname("sap-1-host"), "sap-1-host")
        self.assertEqual(self.st.ssh_hostname("gary@sap-1-host"), "sap-1-host")
        self.assertEqual(self.st.ssh_hostname("user@[2001:db8::1]"), "2001:db8::1")

    def test_parse_dmidecode_size(self) -> None:
        self.assertIsNone(self.st._parse_dmidecode_size("No Module Installed"))
        self.assertEqual(self.st._parse_dmidecode_size("16 GB"), 16 * 1024 * 1024)

    def test_infer_channel_slot_numeric_quad(self) -> None:
        nums = [1, 2, 3, 4]
        self.assertEqual(
            self.st._infer_channel_slot("DIMM1", "", dimm_numbers=nums),
            (0, 0),
        )
        self.assertEqual(
            self.st._infer_channel_slot("DIMM2", "", dimm_numbers=nums),
            (0, 1),
        )
        self.assertEqual(
            self.st._infer_channel_slot("DIMM3", "", dimm_numbers=nums),
            (1, 0),
        )

    def test_peak_bandwidth_mb_s(self) -> None:
        # 2 channels * 8 bytes * 3200 MT/s = 51200 MB/s
        self.assertEqual(self.st._peak_bandwidth_mb_s(2, 3200), 51200.0)


class TestMainWiring(unittest.TestCase):
    """Exercise main() enough to catch missing helpers on real call paths."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.st = load_show_hw_topology()

    def test_local_requires_linux(self) -> None:
        if platform.system() == "Linux":
            self.skipTest("local Linux gate only applies on non-Linux clients")
        with self.assertRaises(SystemExit) as cm:
            self.st.main(["-c"])
        self.assertIn("requires Linux", str(cm.exception))

    def test_remote_resolves_host_helper(self) -> None:
        # Would raise NameError if ensure_host_resolvable were deleted.
        with self.assertRaises(SystemExit) as cm:
            self.st.main(["-c", "this-host-should-not-resolve.invalid"])
        msg = str(cm.exception)
        self.assertIn("cannot be resolved", msg)

    def test_parse_args_cpu_and_host(self) -> None:
        args = self.st.parse_args(["-c", "sap-1-host"])
        self.assertTrue(args.cpu)
        self.assertEqual(args.host, "sap-1-host")


if __name__ == "__main__":
    unittest.main()
