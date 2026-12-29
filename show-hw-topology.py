#!/usr/bin/env python3
"""
Show CPU and/or memory (DIMM) topology on the local or a remote host.

Requires Python 3.9+. Local mode requires Linux (lscpu, dmidecode, sysfs).
From macOS/Windows, pass a Linux host to query over SSH.

Default: CPU topology and DIMM population (with performance checks).

  -c / --cpu     CPU topology only
  -m / --memory  DIMM / memory topology only
  -v / --verbose With memory output, also show NUMA layout

With no host argument, queries the local machine. With a host (or user@host),
runs over SSH.

DIMM channel/slot labels are inferred from firmware Locator / Bank Locator
strings (and common numeric DIMM1..N layouts). That mapping is best-effort and
not universal across vendors; treat channel advice as a hint, not gospel.
"""

from __future__ import annotations

import argparse
import getpass
import os
import platform
import re
import socket
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass

# (socket, core) -> sorted list of logical CPU IDs (siblings)
Topology = dict[tuple[int, int], list[int]]

COLS_PER_ROW = 8
LSCPU_CMD = ["lscpu", "-p=CPU,CORE,SOCKET,NODE"]
# Quiet SSH: hide host-key / banner warnings while still failing on real errors.
SSH_BASE = ["ssh", "-q"]

# Remote-friendly dump of NUMA node meminfo / cpulist / distance from sysfs.
_MEMORY_TOPOLOGY_SCRIPT = r"""
set -e
shopt -s nullglob
nodes=(/sys/devices/system/node/node[0-9]*)
if (( ${#nodes[@]} == 0 )); then
  echo "NO_NODES"
  exit 0
fi
for npath in "${nodes[@]}"; do
  id="${npath##*node}"
  echo "NODE ${id}"
  awk '/MemTotal:|MemFree:|MemUsed:/ {print}' "$npath/meminfo"
  if [[ -r "$npath/cpulist" ]]; then
    echo "CPULIST $(cat "$npath/cpulist")"
  else
    echo "CPULIST"
  fi
  if [[ -r "$npath/distance" ]]; then
    echo "DISTANCE $(cat "$npath/distance")"
  else
    echo "DISTANCE"
  fi
done
"""

_SOCKET_PATTERNS = [
    re.compile(r"\b(?:CPU|PROC|PROCESSOR|SOCKET|SOCK|P)\s*0*(\d+)\b", re.I),
    re.compile(r"\b(?:CPU|PROC|PROCESSOR|SOCKET|SOCK|P)0*(\d+)\b", re.I),
]

_CHANNEL_LETTER_RE = re.compile(
    r"(?:DIMM[_-]?)?(?:CHANNEL[_-]?)?([A-H])[_-]?(\d+)\b",
    re.I,
)

_DIMM_NUM_RE = re.compile(r"^DIMM\s*0*(\d+)$", re.I)

_CHANNEL_INDEX_RE = re.compile(
    r"\bCH(?:ANNEL)?[_-]?(\d+)[_-]?(?:DIMM|SLOT)?[_-]?(\d+)\b",
    re.I,
)


def ssh_hostname(target: str) -> str:
    """Extract the hostname from an SSH target (`host` or `user@host`)."""
    if "@" in target:
        _, _, host = target.rpartition("@")
    else:
        host = target
    host = host.strip()
    # SSH IPv6 form: user@[2001:db8::1]
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def require_linux_for_local(host: str | None) -> None:
    """Local probes need Linux; allow any client OS when targeting a remote host."""
    if host:
        return
    if platform.system() == "Linux":
        return
    sys.exit(
        f"Error: local mode requires Linux (this OS is {platform.system()!r}). "
        "Pass a Linux host to query over SSH, e.g. "
        "show-hw-topology.py user@linux-host"
    )


def ensure_host_resolvable(target: str) -> None:
    """Exit with a clear error if the SSH target's hostname cannot be resolved."""
    host = ssh_hostname(target)
    if not host:
        sys.exit("Error: host cannot be resolved (empty hostname).")
    try:
        socket.getaddrinfo(host, None)
    except socket.gaierror:
        sys.exit(f"Error: host '{host}' cannot be resolved.")


class Ansi:
    """Terminal colors; no-ops when stdout is not a TTY or --no-color."""

    def __init__(self, enabled: bool | None = None):
        if enabled is None:
            enabled = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def magenta(self, text: str) -> str:
        return self._wrap("35", text)

@dataclass(frozen=True)
class NumaNode:
    id: int
    mem_total_kb: int
    mem_free_kb: int
    mem_used_kb: int
    cpulist: str
    cpus: list[int]
    distances: list[int]

@dataclass(frozen=True)
class DimmModule:
    """One SMBIOS Memory Device (type 17) slot, populated or empty."""

    locator: str
    bank_locator: str
    size_kib: int | None  # None => empty / not installed
    dimm_type: str
    socket: int | None
    speed_mts: int | None = None  # native module speed
    configured_speed_mts: int | None = None
    part_number: str = ""
    rank: int | None = None
    # Inferred memory channel id within the socket (0-based), when known.
    channel: int | None = None
    # Position within the channel (0 = preferred first slot).
    slot_in_channel: int | None = None

def fetch_lscpu(host: str | None = None) -> str:
    """Run lscpu locally, or on a remote host via SSH."""
    if host:
        cmd = [*SSH_BASE, host, "lscpu", "-p=CPU,CORE,SOCKET,NODE"]
    else:
        cmd = list(LSCPU_CMD)

    try:
        return subprocess.check_output(cmd, text=True)
    except FileNotFoundError as err:
        missing = "ssh" if host and err.filename == "ssh" else "lscpu"
        sys.exit(f"Error: '{missing}' command not found.")
    except subprocess.CalledProcessError as err:
        where = f" on {host}" if host else ""
        sys.exit(f"Error running lscpu{where}: {err}")

def parse_lscpu_output(output: str) -> Topology:
    """Parse parsable lscpu output into (socket, core) -> [logical CPU IDs]."""
    core_map: Topology = defaultdict(list)
    for line in output.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        parts = line.strip().split(",")
        # lscpu -p=CPU,CORE,SOCKET[,NODE] — need at least the first three.
        if len(parts) < 3:
            continue
        try:
            cpu = int(parts[0])
            core = int(parts[1])
            socket = int(parts[2])
        except ValueError:
            continue
        core_map[(socket, core)].append(cpu)

    for key in core_map:
        core_map[key].sort()

    return dict(sorted(core_map.items()))

def get_topology(host: str | None = None) -> Topology:
    """Fetch and parse CPU topology from the local or remote host."""
    return parse_lscpu_output(fetch_lscpu(host))

def get_cpu_model(host: str | None = None) -> str | None:
    """Fetch CPU model name from lscpu output."""
    if host:
        cmd = [*SSH_BASE, host, "lscpu"]
    else:
        cmd = ["lscpu"]

    try:
        output = subprocess.check_output(cmd, text=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        # If lscpu fails, return None silently
        return None

    for line in output.splitlines():
        if line.startswith("Model name:"):
            # Extract everything after "Model name:" and strip
            return line.split(":", 1)[1].strip()
    return None

def _parse_cpulist(text: str) -> list[int]:
    """Expand a kernel cpulist like '0-3,8,10-11' into sorted CPU IDs."""
    cpus: list[int] = []
    text = text.strip()
    if not text:
        return cpus
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            cpus.extend(range(int(start_s), int(end_s) + 1))
        else:
            cpus.append(int(part))
    return sorted(cpus)

def parse_memory_topology(output: str) -> list[NumaNode]:
    """Parse the sysfs dump produced by _MEMORY_TOPOLOGY_SCRIPT."""
    if not output.strip() or output.strip() == "NO_NODES":
        return []

    nodes: list[NumaNode] = []
    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        cpulist = cur.get("cpulist", "")
        nodes.append(
            NumaNode(
                id=cur["id"],
                mem_total_kb=cur.get("MemTotal", 0),
                mem_free_kb=cur.get("MemFree", 0),
                mem_used_kb=cur.get("MemUsed", 0),
                cpulist=cpulist,
                cpus=_parse_cpulist(cpulist),
                distances=cur.get("distances", []),
            )
        )
        cur = None

    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("NODE "):
            flush()
            cur = {"id": int(line.split()[1])}
            continue
        if cur is None:
            continue
        if line.startswith("CPULIST"):
            cur["cpulist"] = line[len("CPULIST") :].strip()
        elif line.startswith("DISTANCE"):
            rest = line[len("DISTANCE") :].strip()
            cur["distances"] = [int(x) for x in rest.split()] if rest else []
        elif line.startswith("Node ") and ":" in line:
            # "Node 0 MemTotal:  16284864 kB"
            try:
                label = line.split(":", 1)[0].split()[-1]
                value = int(line.split(":", 1)[1].split()[0])
                cur[label] = value
            except (IndexError, ValueError):
                continue

    flush()
    return sorted(nodes, key=lambda n: n.id)

def get_memory_topology(host: str | None = None) -> list[NumaNode]:
    """Read NUMA memory topology from sysfs (local or via SSH)."""
    if host:
        cmd = [*SSH_BASE, host, "bash", "-s"]
        err_missing = "ssh"
        err_what = f"memory topology on {host}"
    else:
        cmd = ["bash", "-s"]
        err_missing = "bash"
        err_what = "memory topology"

    try:
        output = subprocess.check_output(
            cmd,
            input=_MEMORY_TOPOLOGY_SCRIPT,
            text=True,
        )
    except FileNotFoundError:
        sys.exit(f"Error: '{err_missing}' command not found.")
    except subprocess.CalledProcessError as err:
        sys.exit(f"Error fetching {err_what}: {err}")

    return parse_memory_topology(output)

def _infer_socket(locator: str, bank_locator: str) -> int | None:
    """Best-effort socket ID from DMI Locator / Bank Locator strings."""
    text = f"{locator} {bank_locator}".strip()
    if not text:
        return None
    for pattern in _SOCKET_PATTERNS:
        match = pattern.search(text)
        if match:
            return int(match.group(1))
    # Fall back to NUMA node number when that is all the firmware exposes.
    node_match = re.search(r"\bNODE\s*0*(\d+)\b", text, re.I)
    if node_match:
        return int(node_match.group(1))
    return None

def _infer_channel_slot(
    locator: str,
    bank_locator: str,
    *,
    dimm_numbers: list[int] | None = None,
) -> tuple[int | None, int | None]:
    """
    Best-effort (channel, slot_in_channel) from DMI locator strings.

    Not universal firmware truth — silkscreen / SMBIOS naming varies by
    vendor. Prefer explicit CHANNEL/CH patterns when present.

    For bare numeric DIMM1..DIMM4 labels (no channel letter), use consecutive
    pairs as one channel: Ch0={DIMM1,DIMM2}, Ch1={DIMM3,DIMM4}. That matches
    boards where DIMM1+DIMM2 yield single-channel bandwidth (~1x MT/s*8)
    under MLC, while DIMM1+DIMM3 enables dual-channel. First slot of each
    channel is the lower number (DIMM1 before DIMM2, DIMM3 before DIMM4).
    """
    text = f"{locator} {bank_locator}".strip()
    if not text:
        return None, None

    match = _CHANNEL_INDEX_RE.search(text)
    if match:
        slot = int(match.group(2))
        slot_in_channel = slot - 1 if slot >= 1 else slot
        return int(match.group(1)), slot_in_channel

    match = _CHANNEL_LETTER_RE.search(text.replace(" ", ""))
    if match:
        channel = ord(match.group(1).upper()) - ord("A")
        slot = int(match.group(2))
        # Treat 1-based labels as usual; keep 0-based as-is.
        slot_in_channel = slot - 1 if slot >= 1 else slot
        return channel, slot_in_channel

    match = _DIMM_NUM_RE.match(locator.strip())
    if match:
        num = int(match.group(1))
        nums = sorted(set(dimm_numbers or [num]))
        # 2-slot board: each DIMM is its own channel's first slot.
        if nums == [1, 2] or (len(nums) <= 2 and max(nums) <= 2):
            return num - 1, 0
        # 4-slot: consecutive pair per channel ( empirically dual-channel is
        # DIMM1+DIMM3 or DIMM2+DIMM4, not DIMM1+DIMM2).
        if max(nums) <= 4:
            channel = (num - 1) // 2
            slot_in_channel = (num - 1) % 2
            return channel, slot_in_channel
        # 8-slot numeric fallback: 4 channels x 2 slots.
        if max(nums) <= 8:
            channel = (num - 1) // 2
            slot_in_channel = (num - 1) % 2
            return channel, slot_in_channel

    return None, None

def _parse_dmidecode_size(value: str) -> int | None:
    """Parse dmidecode Size field to KiB; None if slot empty."""
    value = value.strip()
    if not value or re.search(r"no module|unknown|not installed|none", value, re.I):
        return None
    match = re.match(r"(\d+)\s*(KB|MB|GB|TB|KiB|MiB|GiB|TiB)\b", value, re.I)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    # dmidecode historically uses SI-ish labels for binary sizes; treat as binary.
    mult = {
        "kb": 1,
        "kib": 1,
        "mb": 1024,
        "mib": 1024,
        "gb": 1024 * 1024,
        "gib": 1024 * 1024,
        "tb": 1024 * 1024 * 1024,
        "tib": 1024 * 1024 * 1024,
    }[unit]
    return amount * mult

def _parse_dmidecode_mts(value: str) -> int | None:
    """Parse a dmidecode speed field like '2133 MT/s' or '2133 MHz'."""
    value = (value or "").strip()
    if not value or re.search(r"unknown|none", value, re.I):
        return None
    match = re.match(r"(\d+)\s*(MT/s|MHz)?", value, re.I)
    if not match:
        return None
    return int(match.group(1))

def _parse_dmidecode_rank(value: str) -> int | None:
    value = (value or "").strip()
    if not value or re.search(r"unknown", value, re.I):
        return None
    match = re.match(r"(\d+)", value)
    return int(match.group(1)) if match else None

def parse_dmidecode_memory(output: str) -> list[DimmModule]:
    """Parse `dmidecode -t memory` into per-slot DIMM records."""
    raw_rows: list[dict[str, str]] = []
    blocks = re.split(r"\n(?=Handle\s+0x)", output)
    for block in blocks:
        if "Memory Device" not in block:
            continue
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if ":" not in line:
                continue
            key, _, val = line.partition(":")
            key = key.strip()
            val = val.strip()
            if key in {
                "Size",
                "Volatile Size",
                "Locator",
                "Bank Locator",
                "Type",
                "Form Factor",
                "Speed",
                "Configured Memory Speed",
                "Part Number",
                "Rank",
            }:
                fields[key] = val
        locator = fields.get("Locator", "")
        size_raw = fields.get("Size") or fields.get("Volatile Size") or ""
        size_kib = _parse_dmidecode_size(size_raw)
        # Skip non-DIMM array overview noise without a locator.
        if not locator and size_kib is None:
            continue
        raw_rows.append(fields)

    dimm_numbers: list[int] = []
    for fields in raw_rows:
        match = _DIMM_NUM_RE.match((fields.get("Locator") or "").strip())
        if match:
            dimm_numbers.append(int(match.group(1)))

    modules: list[DimmModule] = []
    for fields in raw_rows:
        size_raw = fields.get("Size") or fields.get("Volatile Size") or ""
        size_kib = _parse_dmidecode_size(size_raw)
        locator = fields.get("Locator", "")
        bank = fields.get("Bank Locator", "")
        channel, slot_in_channel = _infer_channel_slot(
            locator,
            bank,
            dimm_numbers=dimm_numbers,
        )
        modules.append(
            DimmModule(
                locator=locator,
                bank_locator=bank,
                size_kib=size_kib,
                dimm_type=fields.get("Type", ""),
                socket=_infer_socket(locator, bank),
                speed_mts=_parse_dmidecode_mts(fields.get("Speed", "")),
                configured_speed_mts=_parse_dmidecode_mts(
                    fields.get("Configured Memory Speed", "")
                ),
                part_number=(fields.get("Part Number") or "").strip(),
                rank=_parse_dmidecode_rank(fields.get("Rank", "")),
                channel=channel,
                slot_in_channel=slot_in_channel,
            )
        )
    return modules

def _dmidecode_permission_hint() -> str:
    return (
        "DMI/DIMM data requires root. Re-run in a terminal and enter your "
        "sudo password when prompted, or allow passwordless dmidecode, e.g.\n"
        "    sudo tee /etc/sudoers.d/dmidecode <<'EOF'\n"
        "    %sudo ALL=(root) NOPASSWD: /usr/sbin/dmidecode\n"
        "    EOF"
    )

def _run_dmidecode(
    cmd: list[str],
    *,
    password: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Run a dmidecode command.

    Returns (stdout, error). On success error is None. When password is set,
    it is fed to sudo -S on stdin (collected earlier via getpass so it is not
    echoed).
    """
    try:
        if password is not None:
            result = subprocess.run(
                cmd,
                check=False,
                text=True,
                input=password + "\n",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            output = result.stdout or ""
            if result.returncode != 0:
                err = (result.stderr or output or f"exit {result.returncode}").strip()
                return None, err
            return output, None

        output = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
        return output, None
    except FileNotFoundError:
        return None, f"'{cmd[0]}' command not found"
    except subprocess.CalledProcessError as err:
        combined = (err.output or str(err)).strip()
        return None, combined.splitlines()[-1] if combined else str(err)

def get_dimm_topology(
    host: str | None = None,
) -> tuple[list[DimmModule], str | None]:
    """
    Fetch DIMM inventory via dmidecode (local or SSH).

    Returns (modules, error_message). error_message is set when DMI cannot be
    read (needs root) or dmidecode is missing; modules may still be empty.

    Tries unprivileged dmidecode, then passwordless sudo, then (if a TTY is
    available) prompts with getpass and runs sudo -S so the password is not
    echoed.
    """
    can_prompt = sys.stdin.isatty() and sys.stderr.isatty()

    # Non-interactive attempts first; interactive attempt uses sudo -S with a
    # password gathered via getpass (no echo). -p '' suppresses sudo's own prompt.
    attempts: list[tuple[list[str], bool]] = []
    if host:
        attempts.append(([*SSH_BASE, host, "dmidecode", "-t", "memory"], False))
        attempts.append(
            ([*SSH_BASE, host, "sudo", "-n", "dmidecode", "-t", "memory"], False)
        )
        if can_prompt:
            attempts.append(
                ([*SSH_BASE, host, "sudo -S -p '' dmidecode -t memory"], True)
            )
    else:
        attempts.append((["dmidecode", "-t", "memory"], False))
        attempts.append((["sudo", "-n", "dmidecode", "-t", "memory"], False))
        if can_prompt:
            attempts.append(
                (["sudo", "-S", "-p", "", "dmidecode", "-t", "memory"], True)
            )

    last_err = "dmidecode unavailable"
    saw_permission_error = False
    password: str | None = None
    for cmd, interactive in attempts:
        if interactive:
            print(
                "DIMM inventory needs root on the target host.",
                file=sys.stderr,
            )
            try:
                where = f" for {host}" if host else ""
                password = getpass.getpass(
                    f"Enter sudo password{where}: ",
                    stream=sys.stderr,
                )
            except (EOFError, KeyboardInterrupt):
                return [], "sudo password entry cancelled"
            if not password:
                return [], "empty sudo password"

        output, err = _run_dmidecode(
            cmd,
            password=password if interactive else None,
        )
        if err is not None:
            if re.search(
                r"permission denied|/dev/mem|password is required|"
                r"a terminal is required|no tty|sudo:|Sorry, try again",
                err,
                re.I,
            ):
                saw_permission_error = True
                last_err = err
            else:
                last_err = err
            continue

        modules = parse_dmidecode_memory(output or "")
        if not modules:
            return [], "dmidecode returned no Memory Device entries"
        return modules, None

    if saw_permission_error:
        return [], _dmidecode_permission_hint()
    return [], last_err

def _id_ranges(ids: list[int]) -> str:
    """Collapse sorted integers into compact range text, e.g. '0-3,8,10-11'."""
    if not ids:
        return ""
    ranges: list[str] = []
    start = prev = ids[0]
    for n in ids[1:]:
        if n == prev + 1:
            prev = n
            continue
        ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
        start = prev = n
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ",".join(ranges)

def _fmt_count_range(values: list[int]) -> str:
    lo, hi = min(values), max(values)
    return str(lo) if lo == hi else f"{lo}–{hi}"

def _fmt_kib(kib: int) -> str:
    """Format KiB as a compact GiB/MiB string."""
    if kib >= 1024 * 1024:
        return f"{kib / (1024 * 1024):.1f} GiB"
    if kib >= 1024:
        return f"{kib / 1024:.0f} MiB"
    return f"{kib} KiB"

def _fmt_table(headers: list[str], rows: list[list[str]], ansi: Ansi) -> list[str]:
    """Right-aligned-ish left-padded column table; first column cyan when colored."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: list[str], *, header: bool = False) -> str:
        parts = []
        for i, cell in enumerate(cells):
            text = f"{cell:<{widths[i]}}"
            if header:
                text = ansi.bold(text)
            elif i == 0:
                text = ansi.cyan(text)
            parts.append(text)
        return "  ".join(parts)

    lines = [
        fmt_row(headers, header=True),
        "  ".join("-" * w for w in widths),
    ]
    for row in rows:
        lines.append(fmt_row(row))
    return lines

def _cpu_to_socket(core_map: Topology) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for (socket, _core), threads in core_map.items():
        for cpu in threads:
            mapping[cpu] = socket
    return mapping

def _dimm_transfer_rate_mts(dimms: list[DimmModule]) -> int | None:
    """Effective MT/s for bandwidth estimates (configured, else native)."""
    populated = [d for d in dimms if d.size_kib is not None]
    cfg = [d.configured_speed_mts for d in populated if d.configured_speed_mts]
    if cfg:
        return min(cfg)
    native = [d.speed_mts for d in populated if d.speed_mts]
    return min(native) if native else None

def _peak_bandwidth_mb_s(channels: int, rate_mts: int) -> float:
    """
    Theoretical peak DRAM bandwidth in MB/s (decimal million bytes/sec).

    channels * 8 bytes/transfer * MT/s  (DDR transfers 8 bytes per beat
    on a 64-bit channel). Matches how MLC labels MB/sec.
    """
    return channels * 8.0 * rate_mts

def assess_dimm_performance(dimms: list[DimmModule]) -> list[str]:
    """
    Return human-readable issues when DIMM population is not performance-optimal.

    Checks:
      - mismatched size / speed / part / type among installed modules
      - channel population (prefer 1 DPC across channels before 2 DPC; use
        first slot of each channel; balance across CPU sockets)
      - expected MLC-scale peak bandwidth vs single- vs multi-channel
    """
    issues: list[str] = []
    populated = [d for d in dimms if d.size_kib is not None]
    if len(populated) < 2 and len(dimms) <= 1:
        return issues
    if not populated:
        return issues

    # --- Module matching ---
    sizes = {d.size_kib for d in populated}
    if len(sizes) > 1:
        pretty = ", ".join(sorted({_fmt_kib(s or 0) for s in sizes}))
        issues.append(
            f"Mixed DIMM capacities ({pretty}); matched sizes give better "
            "channel interleave."
        )

    speeds = {d.speed_mts for d in populated if d.speed_mts is not None}
    if len(speeds) > 1:
        pretty = ", ".join(f"{s} MT/s" for s in sorted(speeds))
        cfg = {d.configured_speed_mts for d in populated if d.configured_speed_mts}
        cfg_note = ""
        if cfg:
            cfg_note = f" (running at {min(cfg)} MT/s)"
        issues.append(
            f"Mixed native DIMM speeds ({pretty}){cfg_note}; identical "
            "modules run at full rated speed more reliably."
        )

    parts = {d.part_number for d in populated if d.part_number}
    if len(parts) > 1:
        issues.append(
            "Mixed DIMM part numbers ("
            + ", ".join(sorted(parts))
            + "); use a matched kit for best stability and performance."
        )

    types = {
        d.dimm_type
        for d in populated
        if d.dimm_type and d.dimm_type.lower() != "unknown"
    }
    if len(types) > 1:
        issues.append(
            "Mixed DIMM types ("
            + ", ".join(sorted(types))
            + "); keep a single memory type."
        )

    # --- Channel / slot population ---
    by_socket: dict[int | None, list[DimmModule]] = defaultdict(list)
    for dimm in dimms:
        by_socket[dimm.socket].append(dimm)

    socket_pop_counts: list[tuple[str, int]] = []
    active_channels = 0
    available_channels = 0
    for sock, group in sorted(
        by_socket.items(),
        key=lambda kv: (kv[0] is None, kv[0] if kv[0] is not None else 0),
    ):
        sock_label = f"socket {sock}" if sock is not None else "socket ?"
        sock_populated = [d for d in group if d.size_kib is not None]
        socket_pop_counts.append((sock_label, len(sock_populated)))

        mapped = [d for d in group if d.channel is not None]
        if len(mapped) < 2:
            continue

        channels = sorted({d.channel for d in mapped if d.channel is not None})
        available_channels += len(channels)
        pop_by_ch: dict[int, list[DimmModule]] = defaultdict(list)
        for d in mapped:
            assert d.channel is not None
            if d.size_kib is not None:
                pop_by_ch[d.channel].append(d)

        pop_counts = [len(pop_by_ch.get(ch, [])) for ch in channels]
        if not any(pop_counts):
            continue
        active_channels += sum(1 for n in pop_counts if n > 0)

        # Prefer spreading across channels before stacking 2 DPC.
        if max(pop_counts) >= 2 and min(pop_counts) == 0:
            heavy = [
                f"ch{ch}={len(pop_by_ch[ch])} ({', '.join(d.locator for d in pop_by_ch[ch])})"
                for ch in channels
                if len(pop_by_ch.get(ch, [])) >= 2
            ]
            empty = [f"ch{ch}" for ch in channels if not pop_by_ch.get(ch)]
            issues.append(
                f"Unbalanced channels on {sock_label}: "
                + "; ".join(heavy)
                + f"; empty: {', '.join(empty)}. "
                "Install one DIMM per channel before filling second slots "
                "(single-channel bandwidth until then)."
            )

        # Prefer the first slot of each channel.
        for ch in channels:
            slots = pop_by_ch.get(ch, [])
            if not slots:
                continue
            slot_indexes = [
                d.slot_in_channel
                for d in slots
                if d.slot_in_channel is not None
            ]
            if not slot_indexes:
                continue
            first_empty = any(
                d.channel == ch
                and d.slot_in_channel == 0
                and d.size_kib is None
                for d in mapped
            )
            if first_empty and any(idx and idx > 0 for idx in slot_indexes):
                used = ", ".join(d.locator for d in slots)
                issues.append(
                    f"Channel {ch} on {sock_label} uses secondary slot(s) "
                    f"({used}) while the first slot is empty; move the DIMM "
                    "to the first slot of the channel."
                )

        # Suggest a better pair when 2 DIMMs share one channel.
        if (
            len(sock_populated) == 2
            and len(channels) >= 2
            and max(pop_counts) == 2
            and min(pop_counts) == 0
        ):
            preferred = []
            for ch in channels[:2]:
                for d in sorted(
                    mapped,
                    key=lambda x: (
                        x.slot_in_channel is None,
                        x.slot_in_channel or 0,
                    ),
                ):
                    if d.channel == ch and d.slot_in_channel == 0:
                        preferred.append(d.locator)
                        break
            if len(preferred) == 2:
                issues.append(
                    f"For two DIMMs on {sock_label}, prefer slots "
                    f"{preferred[0]} + {preferred[1]} (dual-channel)."
                )

    known = [(label, n) for label, n in socket_pop_counts if not label.endswith("?")]
    known_counts = [n for _, n in known]
    if len(known_counts) >= 2 and len(set(known_counts)) > 1 and max(known_counts) > 0:
        summary = ", ".join(f"{label}={n}" for label, n in known)
        issues.append(
            f"Uneven DIMM counts across CPU sockets ({summary}); "
            "balance modules across sockets for best throughput."
        )

    # --- Expected peak bandwidth (MLC-scale) ---
    rate = _dimm_transfer_rate_mts(dimms)
    if rate and active_channels and available_channels >= 2:
        cur_mbs = _peak_bandwidth_mb_s(active_channels, rate)
        # Dual-channel (or more) if we can fill one DIMM per channel up to
        # the number of installed modules / available channels.
        target_channels = min(available_channels, len(populated), 2)
        if active_channels < target_channels:
            opt_mbs = _peak_bandwidth_mb_s(target_channels, rate)
            issues.append(
                f"Expected peak DRAM bandwidth ~{cur_mbs/1000:.1f} GB/s "
                f"({active_channels} channel @ {rate} MT/s); dual-channel "
                f"would be ~{opt_mbs/1000:.1f} GB/s. MLC all-reads near "
                f"{cur_mbs/1000:.0f} GB/s indicates single-channel operation."
            )

    return issues

def describe_topology(core_map: Topology, ansi: Ansi, cpu_model: str | None = None) -> str:
    """Compact table of sockets, cores, and threads."""
    sockets: dict[int, list[tuple[int, list[int]]]] = defaultdict(list)
    for (socket, core), threads in core_map.items():
        sockets[socket].append((core, threads))

    n_sockets = len(sockets)
    n_cores = len(core_map)
    n_cpus = sum(len(t) for t in core_map.values())
    threads_per_core = [len(t) for t in core_map.values()]
    sock_word = "socket" if n_sockets == 1 else "sockets"
    core_word = "core" if n_cores == 1 else "cores"
    cpu_word = "CPU" if n_cpus == 1 else "CPUs"
    tpc = _fmt_count_range(threads_per_core)
    tpc_word = "thread/core" if tpc == "1" else "threads/core"

    lines = []
    if cpu_model:
        lines.append(f"{ansi.bold('CPU:')} {cpu_model}")
    else:
        lines.append(ansi.bold("CPU topology"))
    lines.append(
        ansi.dim(
            f"{n_sockets} {sock_word}, {n_cores} {core_word}, "
            f"{n_cpus} {cpu_word}, {tpc} {tpc_word}"
        )
    )
    lines.append("")

    headers = ["Socket", "Cores", "CPUs", "Threads", "Core IDs", "CPU IDs"]
    rows: list[list[str]] = []
    for socket in sorted(sockets):
        cores = sorted(sockets[socket], key=lambda x: x[0])
        all_cpus = sorted(cpu for _, threads in cores for cpu in threads)
        core_ids = [c for c, _ in cores]
        sock_threads = [len(t) for _, t in cores]
        rows.append(
            [
                str(socket),
                str(len(cores)),
                str(len(all_cpus)),
                _fmt_count_range(sock_threads),
                _id_ranges(core_ids),
                _id_ranges(all_cpus),
            ]
        )
    lines.extend(_fmt_table(headers, rows, ansi))
    return "\n".join(lines)

def _sibling_cell(threads: list[int], ansi: Ansi) -> str:
    """Format a core's hardware threads as primary/sibling[/...]."""
    parts = []
    for i, cpu in enumerate(threads):
        text = str(cpu)
        if i == 0:
            parts.append(ansi.green(text))
        else:
            parts.append(ansi.yellow(text))
    return "/".join(parts)

def draw_topology_diagram(core_map: Topology, ansi: Ansi) -> str:
    """
    Per-socket grid of cores: 8 columns per row, each cell primary/sibling.
    Example cell: 0/32
    """
    sockets: dict[int, list[tuple[int, list[int]]]] = defaultdict(list)
    for (socket, core), threads in core_map.items():
        sockets[socket].append((core, threads))

    lines = [ansi.bold("Topology")]

    for socket in sorted(sockets):
        cores = sorted(sockets[socket], key=lambda x: x[0])
        cells = [_sibling_cell(threads, ansi) for _, threads in cores]
        plain_cells = ["/".join(str(c) for c in threads) for _, threads in cores]
        col_width = max((len(c) for c in plain_cells), default=1)
        label = f"Socket {socket}"
        prefix_cont = " " * len(label) + "  "

        for row_i, row_start in enumerate(range(0, len(cells), COLS_PER_ROW)):
            row_cells = cells[row_start : row_start + COLS_PER_ROW]
            row_plain = plain_cells[row_start : row_start + COLS_PER_ROW]
            padded = []
            for colored, plain in zip(row_cells, row_plain):
                pad = col_width - len(plain)
                padded.append(" " * pad + colored)
            while len(padded) < COLS_PER_ROW and len(cells) > COLS_PER_ROW:
                padded.append(" " * col_width)
            prefix = (
                f"{ansi.cyan(ansi.bold(label))}  " if row_i == 0 else prefix_cont
            )
            lines.append(prefix + "  ".join(padded))

    has_siblings = any(len(t) > 1 for t in core_map.values())
    if has_siblings:
        lines.append(ansi.dim("cells: primary/sibling"))
    return "\n".join(lines).rstrip() + "\n"

def describe_dimms_per_socket(
    dimms: list[DimmModule],
    ansi: Ansi,
    error: str | None = None,
) -> str:
    """Summarize populated / empty DIMM slots grouped by CPU socket."""
    lines = [ansi.bold("DIMMs per socket")]

    if error and not dimms:
        lines.append(ansi.dim("  Unavailable:"))
        for err_line in error.splitlines():
            lines.append(ansi.dim(f"    {err_line}"))
        return "\n".join(lines)

    if not dimms:
        lines.append(f"  {ansi.dim('No DIMM slots reported by firmware.')}")
        return "\n".join(lines)

    by_socket: dict[int | None, list[DimmModule]] = defaultdict(list)
    for dimm in dimms:
        by_socket[dimm.socket].append(dimm)

    headers = ["Socket", "Populated", "Empty", "Total size", "Types"]
    rows: list[list[str]] = []
    known_sockets = sorted(s for s in by_socket if s is not None)
    # Unknown last
    socket_order: list[int | None] = [*known_sockets]
    if None in by_socket:
        socket_order.append(None)

    for sock in socket_order:
        group = by_socket[sock]
        populated = [d for d in group if d.size_kib is not None]
        empty = [d for d in group if d.size_kib is None]
        total_kib = sum(d.size_kib or 0 for d in populated)
        types = sorted({d.dimm_type for d in populated if d.dimm_type and d.dimm_type != "Unknown"})
        rows.append(
            [
                str(sock) if sock is not None else "unknown",
                str(len(populated)),
                str(len(empty)),
                _fmt_kib(total_kib) if populated else "-",
                ",".join(types) if types else "-",
            ]
        )

    lines.extend(_fmt_table(headers, rows, ansi))

    populated_all = [d for d in dimms if d.size_kib is not None]
    lines.append("")
    lines.append(
        f"  {len(populated_all)} populated / {len(dimms)} slots"
        f" ({_fmt_kib(sum(d.size_kib or 0 for d in populated_all))} total)"
    )

    # Per-slot map so channel placement is visible when diagnosing performance.
    if populated_all or any(d.channel is not None for d in dimms):
        slot_headers = ["Locator", "Status", "Size", "Speed", "Channel", "Part"]
        slot_rows: list[list[str]] = []
        for d in dimms:
            if d.size_kib is None and not d.locator:
                continue
            if d.channel is not None and d.slot_in_channel is not None:
                ch_label = f"ch{d.channel}/slot{d.slot_in_channel}"
            elif d.channel is not None:
                ch_label = f"ch{d.channel}"
            else:
                ch_label = "-"
            if d.size_kib is None:
                status = "empty"
                size = "-"
                speed = "-"
                part = "-"
            else:
                status = "installed"
                size = _fmt_kib(d.size_kib)
                if d.speed_mts is not None:
                    speed = f"{d.speed_mts} MT/s"
                    if (
                        d.configured_speed_mts is not None
                        and d.configured_speed_mts != d.speed_mts
                    ):
                        speed += f" (cfg {d.configured_speed_mts})"
                else:
                    speed = "-"
                part = d.part_number or "-"
            slot_rows.append(
                [d.locator or "?", status, size, speed, ch_label, part]
            )
        if slot_rows:
            lines.append("")
            lines.append(ansi.bold("DIMM slots"))
            lines.extend(_fmt_table(slot_headers, slot_rows, ansi))

    issues = assess_dimm_performance(dimms)
    lines.append("")
    lines.append(ansi.bold("DIMM performance"))
    if issues:
        lines.append(ansi.yellow("  Not optimal:"))
        for issue in issues:
            lines.append(f"  - {ansi.yellow(issue)}")
    else:
        lines.append(
            ansi.green(
                "  Optimal: matched modules and balanced channel population."
            )
        )
    if any(d.channel is not None for d in dimms):
        lines.append(
            ansi.dim(
                "  Note: channel/slot labels are inferred from firmware "
                "locators and may not match every board's silkscreen."
            )
        )

    if None in by_socket and known_sockets:
        lines.append(
            ansi.dim(
                "  Note: some slots could not be mapped to a socket "
                "(check DMI Locator / Bank Locator strings)."
            )
        )
    if error:
        lines.append(ansi.dim(f"  Note: {error}"))
    return "\n".join(lines)

def describe_memory_layout(
    nodes: list[NumaNode],
    ansi: Ansi,
    core_map: Topology | None = None,
    dimms: list[DimmModule] | None = None,
    dimm_error: str | None = None,
    *,
    verbose: bool = False,
) -> str:
    """DIMMs per socket; with verbose, also NUMA layout and distance matrix."""
    lines: list[str] = []

    if verbose:
        if not nodes:
            lines.append(ansi.bold("Memory / NUMA layout"))
            lines.append("  No NUMA node information found.")
        else:
            cpu_socket = _cpu_to_socket(core_map) if core_map else {}
            headers = ["Node", "Size", "Free", "Used", "CPUs", "Socket(s)"]
            rows: list[list[str]] = []
            for node in nodes:
                sockets = sorted(
                    {cpu_socket[c] for c in node.cpus if c in cpu_socket}
                )
                rows.append(
                    [
                        str(node.id),
                        _fmt_kib(node.mem_total_kb),
                        _fmt_kib(node.mem_free_kb),
                        _fmt_kib(node.mem_used_kb),
                        node.cpulist or _id_ranges(node.cpus) or "-",
                        _id_ranges(sockets) if sockets else "-",
                    ]
                )
            lines.append(ansi.bold("Memory / NUMA layout"))
            lines.extend(_fmt_table(headers, rows, ansi))

            if any(n.distances for n in nodes):
                node_ids = [n.id for n in nodes]
                id_width = max(4, max(len(str(i)) for i in node_ids))
                dist_width = max(
                    id_width,
                    max(
                        (len(str(d)) for n in nodes for d in n.distances),
                        default=2,
                    ),
                )
                lines.append("")
                lines.append(ansi.bold("NUMA distances"))
                header = " " * id_width + "  " + "  ".join(
                    f"{i:>{dist_width}}" for i in node_ids
                )
                lines.append(ansi.dim(header))
                for node in nodes:
                    dist_map = {
                        node_ids[i]: node.distances[i]
                        for i in range(min(len(node_ids), len(node.distances)))
                    }
                    cells = "  ".join(
                        f"{dist_map.get(j, '-'):>{dist_width}}" for j in node_ids
                    )
                    lines.append(
                        f"{ansi.cyan(f'{node.id:>{id_width}}')}  {cells}"
                    )

            total = sum(n.mem_total_kb for n in nodes)
            lines.append("")
            lines.append(
                f"  Total memory: {_fmt_kib(total)} "
                f"across {len(nodes)} NUMA node(s)"
            )
        lines.append("")

    lines.append(describe_dimms_per_socket(dimms or [], ansi, error=dimm_error))
    return "\n".join(lines).rstrip() + "\n"

def format_topology_report(
    core_map: Topology | None,
    ansi: Ansi,
    *,
    show_cpu: bool = True,
    show_memory: bool = True,
    diagram: bool = True,
    verbose: bool = False,
    memory_nodes: list[NumaNode] | None = None,
    dimms: list[DimmModule] | None = None,
    dimm_error: str | None = None,
    host: str | None = None,
    cpu_model: str | None = None,
) -> str:
    """Topology report: CPU and/or DIMM/NUMA sections."""
    parts: list[str] = []
    if host:
        parts.append(f"{ansi.bold('Host:')} {host}")
    if show_cpu:
        if core_map is None:
            raise ValueError("core_map required when show_cpu is True")
        parts.append(describe_topology(core_map, ansi, cpu_model=cpu_model))
        parts.append("")
        if diagram:
            parts.append(draw_topology_diagram(core_map, ansi))
    if show_memory:
        nodes = memory_nodes if memory_nodes is not None else []
        parts.append(
            describe_memory_layout(
                nodes,
                ansi,
                core_map,
                dimms=dimms,
                dimm_error=dimm_error,
                verbose=verbose,
            )
        )
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Show CPU and/or memory (DIMM) topology (Python 3.9+). "
            "Default shows both. With no host, runs locally; otherwise "
            "connects via SSH. DIMM channel/slot mapping is inferred from "
            "firmware locator strings and is board-dependent — use as a hint."
        )
    )
    parser.add_argument(
        "host",
        nargs="?",
        default=None,
        help="Optional remote host or user@host",
    )
    section = parser.add_mutually_exclusive_group()
    section.add_argument(
        "-c",
        "--cpu",
        action="store_true",
        help="Show CPU topology only",
    )
    section.add_argument(
        "-m",
        "--memory",
        action="store_true",
        help=(
            "Show DIMM / memory topology only "
            "(add -v for NUMA layout)"
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="With memory output, also show NUMA layout and distances",
    )
    parser.add_argument(
        "--no-diagram",
        action="store_true",
        help="When showing CPU topology, skip the per-socket core grid",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    require_linux_for_local(args.host)
    ansi = Ansi(enabled=False if args.no_color else None)
    if args.host:
        ensure_host_resolvable(args.host)

    # Default: both. -c => CPU only. -m => memory only.
    show_cpu = not args.memory
    show_memory = not args.cpu

    core_map: Topology | None = None
    cpu_model: str | None = None
    if show_cpu or (show_memory and args.verbose):
        core_map = get_topology(args.host)
        if show_cpu:
            if not core_map:
                sys.exit("Error: no CPU topology data returned.")
            cpu_model = get_cpu_model(args.host)

    memory_nodes = None
    dimms = None
    dimm_error = None
    if show_memory:
        dimms, dimm_error = get_dimm_topology(args.host)
        if args.verbose:
            memory_nodes = get_memory_topology(args.host)

    print(
        format_topology_report(
            core_map,
            ansi,
            show_cpu=show_cpu,
            show_memory=show_memory,
            diagram=not args.no_diagram,
            verbose=args.verbose,
            memory_nodes=memory_nodes,
            dimms=dimms,
            dimm_error=dimm_error,
            host=args.host,
            cpu_model=cpu_model,
        ),
        end="",
    )


if __name__ == "__main__":
    main()
