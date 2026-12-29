#!/usr/bin/env python3
"""Tests for generate-htop-config."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "generate-htop-config"

_REQUIRED = (
    "parse_lscpu_output",
    "columns_from_topology",
    "htop_meter_columns",
    "generate_htoprc",
    "parse_args",
    "main",
)

# Dual-socket HT: 2 cores/socket × 2 threads.
_DUAL_SOCKET_LSCPU = """\
# CPU,Core,Socket,Node
0,0,0,0
1,0,0,0
2,1,0,0
3,1,0,0
4,0,1,1
5,0,1,1
6,1,1,1
7,1,1,1
"""

# Single socket, no HT.
_SINGLE_SOCKET_LSCPU = """\
0,0,0,0
1,1,0,0
2,2,0,0
"""


def load_generate_htop_config():
    """Load extensionless generate-htop-config as a module."""
    name = "generate_htop_config"
    if name in sys.modules and hasattr(sys.modules[name], "parse_lscpu_output"):
        return sys.modules[name]
    loader = SourceFileLoader(name, str(SCRIPT))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestGenerateHtopConfigAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_generate_htop_config()

    def test_required_symbols(self) -> None:
        for name in _REQUIRED:
            self.assertTrue(hasattr(self.mod, name), f"missing {name}")
            self.assertTrue(callable(getattr(self.mod, name)), name)

    def test_script_is_executable_file(self) -> None:
        self.assertTrue(SCRIPT.is_file())
        self.assertTrue(SCRIPT.stat().st_mode & 0o111)


class TestParsers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_generate_htop_config()

    def test_parse_lscpu_dual_socket(self) -> None:
        topo = self.mod.parse_lscpu_output(_DUAL_SOCKET_LSCPU)
        self.assertEqual(
            topo,
            {
                (0, 0): [0, 1],
                (0, 1): [2, 3],
                (1, 0): [4, 5],
                (1, 1): [6, 7],
            },
        )

    def test_columns_from_topology(self) -> None:
        topo = self.mod.parse_lscpu_output(_DUAL_SOCKET_LSCPU)
        left, right = self.mod.columns_from_topology(topo)
        self.assertEqual(left, [0, 2, 4, 6])
        self.assertEqual(right, [1, 3, 5, 7])

    def test_htop_meter_columns_four_way(self) -> None:
        topo = self.mod.parse_lscpu_output(_DUAL_SOCKET_LSCPU)
        layout, cols = self.mod.htop_meter_columns(topo)
        self.assertEqual(layout, "four_25_25_25_25")
        self.assertEqual(len(cols), 4)
        # Column 0: S0 primaries — CPU(1)=linux0, CPU(3)=linux2
        self.assertIn("CPU(1)", cols[0][0])
        self.assertIn("CPU(3)", cols[0][0])
        self.assertIn("Memory", cols[0][0])
        # Column 1: S0 siblings
        self.assertIn("CPU(2)", cols[1][0])
        self.assertIn("CPU(4)", cols[1][0])
        # Column 3: S1 siblings + system meters
        self.assertIn("Tasks", cols[3][0])
        self.assertIn("LoadAverage", cols[3][0])

    def test_generate_htoprc_contains_layout(self) -> None:
        topo = self.mod.parse_lscpu_output(_DUAL_SOCKET_LSCPU)
        text = self.mod.generate_htoprc(topo)
        self.assertIn("header_layout=four_25_25_25_25", text)
        self.assertIn("cpu_count_from_one=0", text)
        self.assertIn("column_meters_0=", text)
        self.assertIn("CPU(1)", text)

    def test_single_socket_two_column_layout(self) -> None:
        topo = self.mod.parse_lscpu_output(_SINGLE_SOCKET_LSCPU)
        layout, cols = self.mod.htop_meter_columns(topo)
        self.assertTrue(layout.startswith("two_"), layout)
        self.assertEqual(len(cols), 2)
        left, _right = self.mod.columns_from_topology(topo)
        self.assertEqual(left, [0, 1, 2])
        self.assertEqual(_right, [])


class TestCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_generate_htop_config()

    def test_parse_args_describe_only(self) -> None:
        args = self.mod.parse_args(["--describe-only", "--no-color"])
        self.assertTrue(args.describe_only)
        self.assertTrue(args.no_color)
        self.assertFalse(args.diagram)

    def test_main_describe_only_no_write(self) -> None:
        topo = self.mod.parse_lscpu_output(_DUAL_SOCKET_LSCPU)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(self.mod, "get_topology", return_value=topo), mock.patch.object(
                self.mod, "get_cpu_model", return_value="Test CPU"
            ), mock.patch.object(self.mod.Path, "home", return_value=home):
                self.mod.main(["--describe-only", "--no-color"])
            cores = home / ".config" / "htop" / "htoprc-cores"
            self.assertFalse(cores.exists())

    def test_main_writes_htoprc_cores(self) -> None:
        topo = self.mod.parse_lscpu_output(_DUAL_SOCKET_LSCPU)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(self.mod, "get_topology", return_value=topo), mock.patch.object(
                self.mod.Path, "home", return_value=home
            ):
                self.mod.main(["--no-color"])
            cores = home / ".config" / "htop" / "htoprc-cores"
            self.assertTrue(cores.is_file())
            text = cores.read_text()
            self.assertIn("header_layout=four_25_25_25_25", text)


if __name__ == "__main__":
    unittest.main()
