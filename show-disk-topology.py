#!/usr/bin/env python3
"""
Show disk topology (whole disks and partitions) on the local or a remote host.

Default (--all): list every whole disk and show LVM/mdraid, mounts, and any
existing filesystem or partition map.

  --free  only disks that are not mounted and not part of LVM or mdraid
  --used  disks that are mounted or part of LVM/mdraid
  --all   all whole disks (default; kept as an explicit switch)

With no host argument, queries the local machine. With a host (or user@host),
runs the inventory over SSH.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any

SSH_BASE = ["ssh", "-q"]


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


def ensure_host_resolvable(target: str) -> None:
    """Exit with a clear error if the SSH target's hostname cannot be resolved."""
    host = ssh_hostname(target)
    if not host:
        sys.exit("Error: host cannot be resolved (empty hostname).")
    try:
        socket.getaddrinfo(host, None)
    except socket.gaierror:
        sys.exit(f"Error: host '{host}' cannot be resolved.")

# Whole-disk types we care about for "free disks". Skip ephemeral/virtual noise.
_SKIP_DISK_TYPES = frozenset({"loop", "rom", "ram"})

# Remote-friendly dump: lsblk JSON, LVM PVs, last-mount hints for filesystems.
_DISK_INVENTORY_SCRIPT = r"""
set -e
echo '===LSBLK==='
if ! lsblk -J -b -o NAME,PATH,KNAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,PKNAME,MODEL,SERIAL,TRAN,ROTA,RM,PTTYPE,UUID,LABEL,STATE 2>/dev/null; then
  echo 'LSBLK_UNAVAILABLE'
fi

echo '===PVS==='
# Non-interactive SSH often omits /usr/sbin from PATH; probe common locations.
PVS_BIN=""
for cand in pvs /usr/sbin/pvs /sbin/pvs; do
  if command -v "$cand" >/dev/null 2>&1; then
    PVS_BIN=$(command -v "$cand")
    break
  elif [ -x "$cand" ]; then
    PVS_BIN=$cand
    break
  fi
done
if [ -n "$PVS_BIN" ]; then
  # Best-effort; try unprivileged then passwordless sudo.
  if ! "$PVS_BIN" --noheadings --separator '|' -o pv_name,vg_name,pv_size,pv_free 2>/dev/null; then
    if command -v sudo >/dev/null 2>&1 && sudo -n "$PVS_BIN" --noheadings --separator '|' -o pv_name,vg_name,pv_size,pv_free 2>/dev/null; then
      :
    else
      echo 'PVS_UNAVAILABLE'
    fi
  fi
else
  echo 'NO_LVM'
fi

echo '===LASTMOUNT==='
# Prefer PATH; fall back to building /dev/NAME. Skip empty/unknown fstypes.
while IFS= read -r line; do
  [ -n "$line" ] || continue
  path=$(printf '%s\n' "$line" | awk '{print $1}')
  fstype=$(printf '%s\n' "$line" | awk '{print $2}')
  [ -n "$path" ] && [ -n "$fstype" ] || continue
  case "$fstype" in
    ext2|ext3|ext4)
      out=""
      if command -v tune2fs >/dev/null 2>&1; then
        out=$(tune2fs -l "$path" 2>/dev/null || true)
        if [ -z "$out" ] && command -v sudo >/dev/null 2>&1; then
          out=$(sudo -n tune2fs -l "$path" 2>/dev/null || true)
        fi
      fi
      if [ -n "$out" ]; then
        last_time=$(printf '%s\n' "$out" | sed -n 's/^Last mount time:[[:space:]]*//p' | head -1)
        last_on=$(printf '%s\n' "$out" | sed -n 's/^Last mounted on:[[:space:]]*//p' | head -1)
        printf 'DEV %s FSTYPE %s TIME %s ON %s\n' \
          "$path" "$fstype" "${last_time:-?}" "${last_on:-?}"
      else
        printf 'DEV %s FSTYPE %s TIME ? ON ?\n' "$path" "$fstype"
      fi
      ;;
    xfs)
      # xfs does not expose a simple "last mounted" via tune2fs; note fstype only.
      printf 'DEV %s FSTYPE %s TIME unknown ON unknown\n' "$path" "$fstype"
      ;;
    *)
      printf 'DEV %s FSTYPE %s TIME unknown ON unknown\n' "$path" "$fstype"
      ;;
  esac
done <<EOF
$(lsblk -ln -o PATH,FSTYPE 2>/dev/null | awk 'NF==2 {print}')
EOF
"""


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
class BlockDevice:
    """One lsblk node (disk, partition, or other)."""

    name: str
    path: str
    size: int
    type: str
    fstype: str | None = None
    mountpoint: str | None = None
    pkname: str | None = None
    model: str | None = None
    serial: str | None = None
    tran: str | None = None
    rota: bool | None = None
    rm: bool | None = None
    pttype: str | None = None
    uuid: str | None = None
    label: str | None = None
    state: str | None = None
    children: tuple["BlockDevice", ...] = ()


@dataclass(frozen=True)
class PhysicalVolume:
    name: str
    vg: str | None
    size: str | None = None
    free: str | None = None


@dataclass(frozen=True)
class LastMountInfo:
    device: str
    fstype: str
    last_mount_time: str | None
    last_mounted_on: str | None


@dataclass
class PartitionAssessment:
    """Disposition of one partition (or other direct child) of a whole disk."""

    device: BlockDevice
    is_free: bool
    busy_reasons: list[str] = field(default_factory=list)
    last_mount: LastMountInfo | None = None

    @property
    def disposition(self) -> str:
        """Short human label for how this partition is currently used."""
        if self.busy_reasons:
            return "; ".join(self.busy_reasons)
        fstype = (self.device.fstype or "").lower()
        if self.device.fstype and fstype not in {"linux_raid_member", "lvm2_member"}:
            return f"{self.device.fstype} (not mounted)"
        if fstype == "lvm2_member":
            return "LVM PV (not in active VG?)"
        if fstype == "linux_raid_member":
            return "mdraid member (inactive?)"
        return "empty"


@dataclass
class DiskAssessment:
    """Whole-disk view with free/busy classification and related metadata."""

    disk: BlockDevice
    is_free: bool
    busy_reasons: list[str] = field(default_factory=list)
    has_partition_table: bool = False
    has_filesystem: bool = False
    filesystem_types: list[str] = field(default_factory=list)
    mounted_paths: list[str] = field(default_factory=list)
    lvm_pvs: list[str] = field(default_factory=list)
    lvm_vgs: list[str] = field(default_factory=list)
    md_arrays: list[str] = field(default_factory=list)
    last_mounts: list[LastMountInfo] = field(default_factory=list)
    partitions: list[PartitionAssessment] = field(default_factory=list)

    @property
    def is_used(self) -> bool:
        """
        Disk is "used" per show-disk-topology --used: mounted, LVM PV, or mdraid.

        An unmounted filesystem alone still counts as free (shown by --free /
        --all, not --used).
        """
        return not self.is_free

    @property
    def show_partitions(self) -> bool:
        """Expand per-partition rows when there are multiple children to describe."""
        return len(self.partitions) > 1


@dataclass(frozen=True)
class DiskInventory:
    devices: tuple[BlockDevice, ...]
    pvs: tuple[PhysicalVolume, ...]
    last_mounts: tuple[LastMountInfo, ...]
    lvm_available: bool
    lsblk_available: bool


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    return int(value)


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes"}:
        return True
    if text in {"0", "false", "no"}:
        return False
    return None


def _parse_block_node(node: dict[str, Any]) -> BlockDevice:
    children_raw = node.get("children") or []
    children = tuple(_parse_block_node(child) for child in children_raw)
    name = _as_str(node.get("name")) or ""
    path = _as_str(node.get("path")) or (f"/dev/{name}" if name else "")
    return BlockDevice(
        name=name,
        path=path,
        size=_as_int(node.get("size")),
        type=(_as_str(node.get("type")) or "").lower(),
        fstype=_as_str(node.get("fstype")),
        mountpoint=_as_str(node.get("mountpoint")),
        pkname=_as_str(node.get("pkname")),
        model=_as_str(node.get("model")),
        serial=_as_str(node.get("serial")),
        tran=_as_str(node.get("tran")),
        rota=_as_bool(node.get("rota")),
        rm=_as_bool(node.get("rm")),
        pttype=_as_str(node.get("pttype")),
        uuid=_as_str(node.get("uuid")),
        label=_as_str(node.get("label")),
        state=_as_str(node.get("state")),
        children=children,
    )


def parse_lsblk_json(output: str) -> list[BlockDevice]:
    """Parse `lsblk -J` JSON into BlockDevice trees."""
    data = json.loads(output)
    return [_parse_block_node(node) for node in data.get("blockdevices", [])]


def parse_pvs_output(output: str) -> list[PhysicalVolume]:
    """Parse `pvs --separator '|'` rows into PhysicalVolume records."""
    pvs: list[PhysicalVolume] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line in {"NO_LVM", "PVS_UNAVAILABLE"}:
            continue
        parts = [p.strip() for p in line.split("|")]
        if not parts or not parts[0]:
            continue
        pvs.append(
            PhysicalVolume(
                name=parts[0],
                vg=_as_str(parts[1]) if len(parts) > 1 else None,
                size=_as_str(parts[2]) if len(parts) > 2 else None,
                free=_as_str(parts[3]) if len(parts) > 3 else None,
            )
        )
    return pvs


_LASTMOUNT_RE = re.compile(
    r"^DEV\s+(?P<dev>\S+)\s+FSTYPE\s+(?P<fstype>\S+)\s+"
    r"TIME\s+(?P<time>.+?)\s+ON\s+(?P<on>.+)\s*$"
)


def parse_last_mount_output(output: str) -> list[LastMountInfo]:
    """Parse LASTMOUNT section lines from the inventory script."""
    mounts: list[LastMountInfo] = []
    for line in output.splitlines():
        line = line.strip()
        match = _LASTMOUNT_RE.match(line)
        if not match:
            continue
        time_raw = match.group("time").strip()
        on_raw = match.group("on").strip()
        mounts.append(
            LastMountInfo(
                device=match.group("dev"),
                fstype=match.group("fstype"),
                last_mount_time=None
                if time_raw in {"?", "unknown", "n/a"}
                else time_raw,
                last_mounted_on=None
                if on_raw in {"?", "unknown", "n/a"}
                else on_raw,
            )
        )
    return mounts


def parse_disk_inventory(output: str) -> DiskInventory:
    """Parse the multi-section dump from `_DISK_INVENTORY_SCRIPT`."""
    sections: dict[str, list[str]] = {
        "LSBLK": [],
        "PVS": [],
        "LASTMOUNT": [],
    }
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("===") and line.endswith("==="):
            name = line.strip("=").strip()
            current = name if name in sections else None
            continue
        if current is None:
            continue
        sections[current].append(line)

    lsblk_text = "\n".join(sections["LSBLK"]).strip()
    lsblk_available = bool(lsblk_text) and "LSBLK_UNAVAILABLE" not in lsblk_text
    devices: list[BlockDevice] = []
    if lsblk_available:
        # lsblk JSON may span many lines; join as-is.
        try:
            devices = parse_lsblk_json(lsblk_text)
        except json.JSONDecodeError:
            lsblk_available = False

    pvs_text = "\n".join(sections["PVS"]).strip()
    lvm_available = "NO_LVM" not in pvs_text and "PVS_UNAVAILABLE" not in pvs_text
    pvs = parse_pvs_output(pvs_text) if lvm_available else []

    last_mounts = parse_last_mount_output("\n".join(sections["LASTMOUNT"]))

    return DiskInventory(
        devices=tuple(devices),
        pvs=tuple(pvs),
        last_mounts=tuple(last_mounts),
        lvm_available=lvm_available and "NO_LVM" not in pvs_text,
        lsblk_available=lsblk_available,
    )


def fetch_disk_inventory(host: str | None = None) -> DiskInventory:
    """Collect disk inventory from the local host or over SSH."""
    if host:
        ensure_host_resolvable(host)
        cmd = [*SSH_BASE, host, "bash", "-s"]
        err_missing = "ssh"
        err_what = f"disk inventory on {host}"
    else:
        cmd = ["bash", "-s"]
        err_missing = "bash"
        err_what = "disk inventory"

    try:
        output = subprocess.check_output(
            cmd,
            input=_DISK_INVENTORY_SCRIPT,
            text=True,
        )
    except FileNotFoundError:
        sys.exit(f"Error: '{err_missing}' command not found.")
    except subprocess.CalledProcessError as err:
        sys.exit(f"Error fetching {err_what}: {err}")

    inventory = parse_disk_inventory(output)
    if not inventory.lsblk_available:
        sys.exit(f"Error: lsblk unavailable while fetching {err_what}.")
    return inventory


def _iter_tree(device: BlockDevice):
    yield device
    for child in device.children:
        yield from _iter_tree(child)


def _normalize_dev(path: str) -> str:
    return path.strip()


def _parse_dm_lvm_name(name: str) -> tuple[str, str] | None:
    """
    Decode device-mapper LVM name ``vg-lv`` (``--`` = literal ``-``).

    Example: ``ubuntu--vg-ubuntu--lv`` → (``ubuntu-vg``, ``ubuntu-lv``).
    """
    base = os.path.basename(name.strip())
    if not base:
        return None
    if base.startswith("vg-") or "/" in base:
        return None
    parts = base.replace("--", "\0").split("-")
    if len(parts) < 2:
        return None
    vg = parts[0].replace("\0", "-")
    lv = "-".join(parts[1:]).replace("\0", "-")
    if not vg or not lv:
        return None
    return vg, lv


def _vgs_from_lvm_children(node: BlockDevice) -> list[str]:
    """Infer VG names from lsblk ``type=lvm`` children when pvs is unavailable."""
    vgs: list[str] = []
    for child in _iter_tree(node):
        if (child.type or "").lower() != "lvm":
            continue
        parsed = _parse_dm_lvm_name(child.name) or _parse_dm_lvm_name(child.path)
        if parsed:
            vgs.append(parsed[0])
    return _uniq(vgs)


def _pv_index(pvs: tuple[PhysicalVolume, ...] | list[PhysicalVolume]) -> dict[str, PhysicalVolume]:
    index: dict[str, PhysicalVolume] = {}
    for pv in pvs:
        index[_normalize_dev(pv.name)] = pv
        # Also index basename for /dev/mapper style mismatches.
        index[os.path.basename(pv.name)] = pv
    return index


_RAID_TYPES = frozenset(
    {
        "raid",
        "raid0",
        "raid1",
        "raid4",
        "raid5",
        "raid6",
        "raid10",
        "md",
    }
)


def _is_mounted(device: BlockDevice) -> bool:
    if device.mountpoint:
        return True
    # Swap shows up as fstype=swap with empty mountpoint on some systems.
    if (device.fstype or "").lower() == "swap":
        return True
    return False


def _is_raid_node(device: BlockDevice) -> bool:
    dtype = (device.type or "").lower()
    if dtype in _RAID_TYPES or dtype.startswith("raid"):
        return True
    if (device.fstype or "").lower() == "linux_raid_member":
        return True
    return False


def _uniq(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _node_busy_reasons(
    node: BlockDevice,
    pv_by_name: dict[str, PhysicalVolume],
    *,
    whole_disk: bool = False,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """
    Busy reasons / LVM / md hits for a single block node (not its children).

    Returns (busy_reasons, hit_pvs, hit_vgs, md_arrays).
    """
    busy_reasons: list[str] = []
    hit_pvs: list[str] = []
    hit_vgs: list[str] = []
    md_arrays: list[str] = []
    fstype = (node.fstype or "").lower()

    if _is_mounted(node):
        where = node.mountpoint or f"[swap:{node.path}]"
        busy_reasons.append(f"mounted at {where}")

    if _is_raid_node(node):
        label = node.path or f"/dev/{node.name}"
        md_arrays.append(label)
        if (node.type or "").lower().startswith("raid") or (
            node.type or ""
        ).lower() in _RAID_TYPES:
            busy_reasons.append(f"mdraid array {label}")
        else:
            busy_reasons.append(f"mdraid member ({node.fstype or node.type})")

    matched_pv = False
    for key in (node.path, node.name, f"/dev/{node.name}"):
        if not key:
            continue
        pv = pv_by_name.get(key) or pv_by_name.get(os.path.basename(key))
        if not pv:
            continue
        hit_pvs.append(pv.name)
        if pv.vg:
            hit_vgs.append(pv.vg)
        busy_reasons.append(f"LVM PV in VG {pv.vg}" if pv.vg else "LVM PV")
        matched_pv = True
        break
    if not matched_pv and fstype == "lvm2_member":
        hit_pvs.append(node.path or f"/dev/{node.name}")
        # Fallback: decode VG from active LVs under this PV in the lsblk tree.
        inferred = _vgs_from_lvm_children(node)
        if inferred:
            hit_vgs.extend(inferred)
            vg_label = ",".join(inferred)
            busy_reasons.append(f"LVM PV in VG {vg_label}")
        else:
            busy_reasons.append("LVM PV (lvm2_member)")

    # Prefix partition wording when rolling up into a whole-disk summary.
    if not whole_disk and busy_reasons:
        prefixed: list[str] = []
        for reason in busy_reasons:
            if reason.startswith("mounted at "):
                prefixed.append(f"partition {node.path} {reason}")
            elif reason.startswith("LVM PV"):
                prefixed.append(f"partition {node.path} is {reason}")
            elif reason.startswith("mdraid member"):
                prefixed.append(f"partition {node.path} is {reason}")
            else:
                prefixed.append(reason)
        busy_reasons = prefixed

    return busy_reasons, hit_pvs, hit_vgs, md_arrays


def assess_partition(
    part: BlockDevice,
    pvs: tuple[PhysicalVolume, ...] | list[PhysicalVolume],
    last_mounts: tuple[LastMountInfo, ...] | list[LastMountInfo],
) -> PartitionAssessment:
    """Classify a single partition / disk child."""
    pv_by_name = _pv_index(pvs)
    last_by_dev = {_normalize_dev(m.device): m for m in last_mounts}
    reasons, _, _, _ = _node_busy_reasons(part, pv_by_name, whole_disk=True)

    # Also treat busy children (e.g. part -> crypt/raid) as making the part busy.
    for child in _iter_tree(part):
        if child is part:
            continue
        child_reasons, _, _, _ = _node_busy_reasons(child, pv_by_name, whole_disk=True)
        for reason in child_reasons:
            reasons.append(f"{child.path}: {reason}")

    reasons = _uniq(reasons)
    mount_info = last_by_dev.get(part.path) or last_by_dev.get(f"/dev/{part.name}")
    return PartitionAssessment(
        device=part,
        is_free=not reasons,
        busy_reasons=reasons,
        last_mount=mount_info,
    )


def _reportable_children(disk: BlockDevice) -> list[BlockDevice]:
    """Direct children worth listing (partitions and assembled md arrays)."""
    out: list[BlockDevice] = []
    for child in disk.children:
        ctype = (child.type or "").lower()
        if ctype == "part" or _is_raid_node(child):
            out.append(child)
    return out


def assess_disk(
    disk: BlockDevice,
    pvs: tuple[PhysicalVolume, ...] | list[PhysicalVolume],
    last_mounts: tuple[LastMountInfo, ...] | list[LastMountInfo],
) -> DiskAssessment:
    """Classify a whole disk as free or in-use and collect related metadata."""
    pv_by_name = _pv_index(pvs)
    last_by_dev = {_normalize_dev(m.device): m for m in last_mounts}

    busy_reasons: list[str] = []
    mounted_paths: list[str] = []
    filesystem_types: list[str] = []
    hit_pvs: list[str] = []
    hit_vgs: list[str] = []
    md_arrays: list[str] = []
    disk_last_mounts: list[LastMountInfo] = []

    has_partition_table = bool(disk.pttype)
    has_filesystem = False

    for node in _iter_tree(disk):
        fstype = (node.fstype or "").lower()
        # User-visible filesystems only; LVM/md signatures are handled separately.
        if node.fstype and fstype not in {"linux_raid_member", "lvm2_member"}:
            has_filesystem = True
            if node.fstype not in filesystem_types:
                filesystem_types.append(node.fstype)
        if node.pttype:
            has_partition_table = True

        if _is_mounted(node):
            where = node.mountpoint or f"[swap:{node.path}]"
            mounted_paths.append(f"{node.path} -> {where}")

        whole = node.path == disk.path or node.name == disk.name
        node_reasons, node_pvs, node_vgs, node_mds = _node_busy_reasons(
            node,
            pv_by_name,
            whole_disk=whole,
        )
        busy_reasons.extend(node_reasons)
        hit_pvs.extend(node_pvs)
        hit_vgs.extend(node_vgs)
        md_arrays.extend(node_mds)

        mount_info = last_by_dev.get(node.path) or last_by_dev.get(f"/dev/{node.name}")
        if mount_info:
            disk_last_mounts.append(mount_info)

    partitions = [
        assess_partition(child, pvs, last_mounts)
        for child in _reportable_children(disk)
    ]

    busy_reasons = _uniq(busy_reasons)
    return DiskAssessment(
        disk=disk,
        is_free=not busy_reasons,
        busy_reasons=busy_reasons,
        has_partition_table=has_partition_table,
        has_filesystem=has_filesystem,
        filesystem_types=filesystem_types,
        mounted_paths=_uniq(mounted_paths),
        lvm_pvs=_uniq(hit_pvs),
        lvm_vgs=_uniq(hit_vgs),
        md_arrays=_uniq(md_arrays),
        last_mounts=disk_last_mounts,
        partitions=partitions,
    )


def candidate_disks(inventory: DiskInventory) -> list[DiskAssessment]:
    """Return assessments for real whole disks (excludes loop/rom/ram)."""
    assessments: list[DiskAssessment] = []
    for device in inventory.devices:
        if device.type != "disk":
            continue
        if device.type in _SKIP_DISK_TYPES:
            continue
        # Also skip if name looks like a loop/rom even when type is odd.
        if device.name.startswith(("loop", "ram", "sr")):
            continue
        assessments.append(
            assess_disk(device, inventory.pvs, inventory.last_mounts)
        )
    return assessments


def free_disks(inventory: DiskInventory) -> list[DiskAssessment]:
    """Disks that are not mounted and not part of LVM or mdraid."""
    return [d for d in candidate_disks(inventory) if d.is_free]


def used_disks(inventory: DiskInventory) -> list[DiskAssessment]:
    """Disks that are mounted or part of LVM/mdraid (not merely unmounted fs)."""
    return [d for d in candidate_disks(inventory) if d.is_used]


def select_disks(
    inventory: DiskInventory,
    mode: str = "all",
) -> list[DiskAssessment]:
    """Filter candidate disks for show-disk-topology modes: all, free, used."""
    assessments = candidate_disks(inventory)
    if mode == "free":
        return [a for a in assessments if a.is_free]
    if mode == "used":
        return [a for a in assessments if a.is_used]
    return assessments


def fmt_bytes(num: int) -> str:
    """Format a byte count as a compact human size."""
    if num < 0:
        num = 0
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    value = float(num)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num} B"


def _fmt_table(
    headers: list[str],
    rows: list[list[str]],
    ansi: Ansi,
    *,
    first_col_styles: list[str] | None = None,
) -> list[str]:
    """
    Format a left-padded column table.

    first_col_styles: per-row style for column 0 — "cyan" (default), "dim", or "plain".
    """
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(
        cells: list[str],
        *,
        header: bool = False,
        first_style: str = "cyan",
    ) -> str:
        parts = []
        for i, cell in enumerate(cells):
            text = f"{cell:<{widths[i]}}"
            if header:
                text = ansi.bold(text)
            elif i == 0:
                if first_style == "dim":
                    text = ansi.dim(text)
                elif first_style == "cyan":
                    text = ansi.cyan(text)
            parts.append(text)
        return "  ".join(parts)

    lines = [
        fmt_row(headers, header=True),
        "  ".join("-" * w for w in widths),
    ]
    for idx, row in enumerate(rows):
        style = "cyan"
        if first_col_styles is not None and idx < len(first_col_styles):
            style = first_col_styles[idx]
        lines.append(fmt_row(row, first_style=style))
    return lines


def _media_label(disk: BlockDevice) -> str:
    bits: list[str] = []
    if disk.tran:
        bits.append(disk.tran)
    if disk.rota is True:
        bits.append("HDD")
    elif disk.rota is False:
        bits.append("SSD")
    if disk.rm:
        bits.append("removable")
    return ",".join(bits) if bits else "-"


def _partition_map_label(assessment: DiskAssessment) -> str:
    disk = assessment.disk
    if disk.pttype:
        n_parts = sum(1 for c in disk.children if c.type == "part")
        return f"{disk.pttype} ({n_parts} part" + ("s)" if n_parts != 1 else ")")
    if assessment.has_filesystem and not disk.children:
        return "none (fs on disk)"
    if disk.children:
        return "unknown"
    return "none"


def _filesystem_label(assessment: DiskAssessment) -> str:
    if not assessment.has_filesystem:
        return "-"
    return ",".join(assessment.filesystem_types) if assessment.filesystem_types else "yes"


def _format_last_mount_info(info: LastMountInfo | None, *, has_filesystem: bool) -> str:
    if info is None:
        return "unknown" if has_filesystem else "-"
    time = info.last_mount_time or "unknown"
    if info.last_mounted_on and info.last_mounted_on not in {
        "n/a",
        "(not available)",
    }:
        return f"{time} @ {info.last_mounted_on}"
    return time


def _last_mount_label(assessment: DiskAssessment) -> str:
    # Prefer live mount info when the disk (or a child) is currently mounted.
    if assessment.mounted_paths:
        # Compact: show first mount target only in the table cell.
        first = assessment.mounted_paths[0]
        target = first.split(" -> ", 1)[-1]
        extra = len(assessment.mounted_paths) - 1
        if extra > 0:
            return f"now: {target} (+{extra})"
        return f"now: {target}"

    if not assessment.last_mounts:
        return "unknown" if assessment.has_filesystem else "-"

    # Prefer the whole-disk entry, else the first child entry.
    preferred = None
    for info in assessment.last_mounts:
        if info.device in {assessment.disk.path, f"/dev/{assessment.disk.name}"}:
            preferred = info
            break
    if preferred is None:
        preferred = assessment.last_mounts[0]
    return _format_last_mount_info(preferred, has_filesystem=assessment.has_filesystem)


def _partition_last_mount_label(part: PartitionAssessment) -> str:
    if part.device.mountpoint:
        return f"now: {part.device.mountpoint}"
    if (part.device.fstype or "").lower() == "swap" and _is_mounted(part.device):
        return "now: [swap]"
    has_fs = bool(part.device.fstype) and (part.device.fstype or "").lower() not in {
        "linux_raid_member",
        "lvm2_member",
    }
    return _format_last_mount_info(part.last_mount, has_filesystem=has_fs)


def _partition_filesystem_label(part: PartitionAssessment) -> str:
    fstype = part.device.fstype
    if not fstype:
        return "-"
    return fstype


def _disk_disposition_label(assessment: DiskAssessment) -> str:
    """Whole-disk disposition summary (partition map / fs-on-disk)."""
    return _partition_map_label(assessment)


def _tree_prefix(index: int, total: int) -> str:
    branch = "└─" if index == total - 1 else "├─"
    return f"  {branch}"


def format_disk_report(
    inventory: DiskInventory,
    ansi: Ansi,
    *,
    mode: str = "all",
    host: str | None = None,
) -> str:
    """
    Human-readable disk report for show-disk-topology.

    mode:
      all  — every whole disk (default)
      free — not mounted, not LVM PV, not mdraid
      used — mounted, LVM PV, or mdraid (excludes free disks that only have fs)

    When a disk has multiple partitions, each partition is listed under the
    disk with its own disposition.
    """
    if mode not in {"all", "free", "used"}:
        raise ValueError(f"unknown disk report mode: {mode!r}")

    assessments = candidate_disks(inventory)
    visible = select_disks(inventory, mode)

    lines: list[str] = []
    if host:
        lines.append(f"{ansi.bold('Host:')} {host}")

    titles = {
        "all": "All disks",
        "free": "Free disks",
        "used": "Used disks",
    }
    lines.append(ansi.bold(titles[mode]))

    free_count = sum(1 for a in assessments if a.is_free)
    used_count = sum(1 for a in assessments if a.is_used)
    if inventory.lvm_available:
        lvm_note = f", {len(inventory.pvs)} LVM PV(s)"
    else:
        lvm_note = " (pvs unavailable — VG names may be incomplete)"
    lines.append(
        ansi.dim(
            f"{free_count} free / {used_count} used / {len(assessments)} disk(s)"
            + lvm_note
        )
    )
    lines.append("")

    if not visible:
        empty_msgs = {
            "all": "  No whole disks found.",
            "free": "  No free disks found.",
            "used": "  No used disks found.",
        }
        lines.append(ansi.dim(empty_msgs[mode]))
        if mode != "all" and assessments:
            lines.append(
                ansi.dim("  Tip: re-run with --all to list every whole disk.")
            )
        return "\n".join(lines).rstrip() + "\n"

    headers = [
        "Device",
        "Size",
        "Status",
        "Disposition",
        "Filesystem",
        "Last mounted",
        "Model",
        "Media",
    ]
    rows: list[list[str]] = []
    # Track which body rows are partition children (for dimming / notes).
    row_kinds: list[str] = []
    detail_blocks: list[str] = []

    for assessment in visible:
        disk = assessment.disk
        expand = assessment.show_partitions
        rows.append(
            [
                disk.path or f"/dev/{disk.name}",
                fmt_bytes(disk.size),
                "free" if assessment.is_free else "in use",
                _disk_disposition_label(assessment),
                "-" if expand else _filesystem_label(assessment),
                "-" if expand else _last_mount_label(assessment),
                disk.model or "-",
                _media_label(disk),
            ]
        )
        row_kinds.append("disk")

        if expand:
            total = len(assessment.partitions)
            for i, part in enumerate(assessment.partitions):
                prefix = _tree_prefix(i, total)
                name = part.device.name or part.device.path
                rows.append(
                    [
                        f"{prefix}{name}",
                        fmt_bytes(part.device.size),
                        "free" if part.is_free else "in use",
                        part.disposition,
                        _partition_filesystem_label(part),
                        _partition_last_mount_label(part),
                        "-",
                        "-",
                    ]
                )
                row_kinds.append("part")
        elif not assessment.is_free:
            reasons = "; ".join(assessment.busy_reasons) or "in use"
            detail_blocks.append(
                f"  {ansi.cyan(disk.path)}: {ansi.dim(reasons)}"
            )
        elif assessment.has_filesystem or assessment.has_partition_table:
            notes: list[str] = []
            if assessment.has_partition_table:
                notes.append(f"partition table={disk.pttype or 'yes'}")
            if assessment.has_filesystem:
                notes.append(
                    "filesystem="
                    + (",".join(assessment.filesystem_types) or "yes")
                )
            detail_blocks.append(
                f"  {ansi.cyan(disk.path)}: "
                f"{ansi.yellow('has existing data markers')} ({'; '.join(notes)})"
            )

    first_col_styles = ["dim" if kind == "part" else "cyan" for kind in row_kinds]
    plain_lines = _fmt_table(headers, rows, ansi, first_col_styles=first_col_styles)
    colored_lines = [plain_lines[0], plain_lines[1]]
    for row, plain in zip(rows, plain_lines[2:]):
        status_plain = row[2]
        status_colored = (
            ansi.green(status_plain)
            if status_plain == "free"
            else ansi.yellow(status_plain)
        )
        colored_lines.append(plain.replace(status_plain, status_colored, 1))
    lines.extend(colored_lines)

    if detail_blocks:
        lines.append("")
        lines.append(ansi.bold("Notes"))
        lines.extend(detail_blocks)

    lines.append("")
    lines.append(
        ansi.dim(
            "Free = not mounted, not an LVM PV, and not mdraid "
            "(disk or any partition); unmounted filesystems still count as free. "
            "Used (--used) = mounted or LVM/mdraid only. "
            "Disks with multiple partitions list each partition's disposition."
        )
    )
    return "\n".join(lines).rstrip() + "\n"

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Show disk topology: whole disks/partitions and whether they are "
            "free, in use, or have existing filesystems. With no host, runs "
            "locally; otherwise connects via SSH."
        )
    )
    parser.add_argument(
        "host",
        nargs="?",
        default=None,
        help="Optional remote host or user@host",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "-a",
        "--all",
        action="store_const",
        const="all",
        dest="mode",
        help="Show all whole disks (default)",
    )
    mode.add_argument(
        "-f",
        "--free",
        action="store_const",
        const="free",
        dest="mode",
        help="Show only free disks (not mounted, not LVM/mdraid)",
    )
    mode.add_argument(
        "-u",
        "--used",
        action="store_const",
        const="used",
        dest="mode",
        help="Show disks that are mounted or part of LVM/mdraid",
    )
    parser.set_defaults(mode="all")
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    ansi = Ansi(enabled=False if args.no_color else None)
    inventory = fetch_disk_inventory(args.host)
    print(
        format_disk_report(
            inventory,
            ansi,
            mode=args.mode,
            host=args.host,
        ),
        end="",
    )


if __name__ == "__main__":
    main()
