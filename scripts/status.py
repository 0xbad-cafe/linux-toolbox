#!/usr/bin/env python3
"""Succinct per-tool test status for the linux-toolbox repo."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Not toolbox entry points.
_SKIP = {
    "Makefile",
    "README.md",
    "LICENSE",
    "COPYING",
    ".gitignore",
    ".gitleaks.toml",
}


def list_tools() -> list[str]:
    tools: list[str] = []
    for path in sorted(ROOT.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.name in _SKIP:
            continue
        if path.suffix in {".md", ".toml", ".json"}:
            continue
        # Scripts: *.py or executable / extensionless.
        if path.suffix == ".py" or path.suffix == "" or path.stat().st_mode & 0o111:
            tools.append(path.name)
    return tools


def test_path_for(tool: str) -> Path | None:
    stem = Path(tool).stem.replace("-", "_")
    candidate = ROOT / "tests" / f"test_{stem}.py"
    return candidate if candidate.is_file() else None


def run_tool_tests(test_file: Path) -> tuple[str, int, int]:
    """Return (pass|FAIL, ran, failed) using unittest quiet output."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-p",
            test_file.name,
            "-q",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    # unittest -q prints "OK" or "FAILED (failures=N...)" on stderr typically.
    out = (proc.stdout or "") + (proc.stderr or "")
    ran = 0
    failed = 0
    # "Ran N tests in …"
    for line in out.splitlines():
        if line.startswith("Ran "):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                ran = int(parts[1])
        if "failures=" in line or "errors=" in line:
            # FAILED (failures=1, errors=2)
            import re

            for kind in ("failures", "errors"):
                m = re.search(rf"{kind}=(\d+)", line)
                if m:
                    failed += int(m.group(1))
    if proc.returncode == 0:
        return "pass", ran, 0
    return "FAIL", ran, failed or 1


def main() -> int:
    tools = list_tools()
    print(f"linux-toolbox: {ROOT}")
    print()
    hdr = f"{'TOOL':<28} {'TESTS':<28} {'STATUS':<6} DETAIL"
    print(hdr)
    print("-" * len(hdr))

    missing = 0
    failed_tools = 0
    passed_tools = 0
    for tool in tools:
        test = test_path_for(tool)
        if test is None:
            # Shell wrappers (e.g. htop-cores) often have no unit tests.
            print(f"{tool:<28} {'—':<28} {'—':<6} no unit tests")
            missing += 1
            continue
        status, ran, nfail = run_tool_tests(test)
        detail = f"{ran} tests" if status == "pass" else f"{nfail} failing / {ran} ran"
        print(f"{tool:<28} {test.name:<28} {status:<6} {detail}")
        if status == "pass":
            passed_tools += 1
        else:
            failed_tools += 1

    print()
    print(
        f"Summary: {passed_tools} pass, {failed_tools} fail, "
        f"{missing} without tests ({len(tools)} tools)"
    )
    return 1 if failed_tools else 0


if __name__ == "__main__":
    raise SystemExit(main())
