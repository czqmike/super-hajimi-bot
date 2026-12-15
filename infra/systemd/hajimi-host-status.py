"""Publish a read-only AstrBot health snapshot from the Linux host."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

OUTPUT = Path("/home/ubuntu/astrbot-stack/ops-status/server-status.json")
PROC = Path("/proc")
NET_DEVICES = Path("/sys/class/net")
SERVICE_NAMES = ("astrbot", "napcat")
SAMPLE_SECONDS = 1
DOCKER_FORMAT = (
    '{"name":{{json .Name}},"status":{{json .State.Status}},'
    '"started_at":{{json .State.StartedAt}},"restart_count":{{json .RestartCount}}}'
)


@dataclass(frozen=True)
class InterfaceCounters:
    """Linux byte counters and the index of the sampled interface."""

    name: str
    index: int
    received: int
    sent: int


def _cpu_counters() -> tuple[int, int]:
    fields = (PROC / "stat").read_text().splitlines()[0].split()
    # The first eight counters already account for guest CPU time.
    counters = [int(value) for value in fields[1:9]]
    return sum(counters), counters[3] + counters[4]


def _default_interface() -> InterfaceCounters | None:
    try:
        routes = (PROC / "net" / "route").read_text().splitlines()[1:]
        candidates = []
        for route in routes:
            name, destination, _, flags, _, _, metric, mask, *_ = route.split()
            if destination != "00000000" or mask != "00000000" or not int(flags, 16) & 1:
                continue
            if name == "lo" or name.startswith(
                ("docker", "veth", "br-", "virbr", "podman", "cni", "lxc")
            ):
                continue
            device = NET_DEVICES / name
            if (device / "bridge").is_dir():
                continue
            candidates.append((int(metric), name))
        if not candidates:
            return None
        _, name = min(candidates)
        device = NET_DEVICES / name
        return InterfaceCounters(
            name,
            int((device / "ifindex").read_text()),
            int((device / "statistics" / "rx_bytes").read_text()),
            int((device / "statistics" / "tx_bytes").read_text()),
        )
    except (OSError, ValueError):
        return None


def _services() -> dict[str, dict | None]:
    services = dict.fromkeys(SERVICE_NAMES)
    try:
        inspect = subprocess.run(
            ["/usr/bin/docker", "inspect", "--type", "container", "--format", DOCKER_FORMAT]
            + list(SERVICE_NAMES),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return services

    # Docker can still return one record when the other container is absent.
    for line in inspect.stdout.splitlines():
        try:
            record = json.loads(line)
            name = record["name"].removeprefix("/")
            if name in services:
                started = record["started_at"]
                services[name] = {
                    "status": record["status"],
                    "started_at": None if started.startswith("0001-01-01") else started,
                    "restart_count": record["restart_count"],
                }
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return services


def collect_snapshot() -> dict:
    """Sample host resources and inspect the two containers.

    Returns:
        The version 1 snapshot dictionary.
    """
    started = time.monotonic()
    cpu_before, idle_before = _cpu_counters()
    net_before = _default_interface()
    time.sleep(SAMPLE_SECONDS)
    cpu_after, idle_after = _cpu_counters()
    net_after = _default_interface()
    elapsed = time.monotonic() - started
    sampled_at = datetime.now(timezone.utc)

    cpu_delta = cpu_after - cpu_before
    idle_delta = idle_after - idle_before
    cpu_percent = None
    if cpu_delta > 0 and 0 <= idle_delta <= cpu_delta:
        cpu_percent = round((cpu_delta - idle_delta) * 100 / cpu_delta, 2)
    network = None
    if net_after is not None:
        rx_rate = tx_rate = None
        if net_before and (net_before.name, net_before.index) == (
            net_after.name,
            net_after.index,
        ):
            rx_delta = net_after.received - net_before.received
            tx_delta = net_after.sent - net_before.sent
            if rx_delta >= 0 and tx_delta >= 0:
                rx_rate, tx_rate = rx_delta / elapsed, tx_delta / elapsed
        network = {
            "interface": net_after.name,
            "counter_scope": "since_interface_counter_reset",
            "received_bytes": net_after.received,
            "sent_bytes": net_after.sent,
            "received_bytes_per_second": rx_rate,
            "sent_bytes_per_second": tx_rate,
        }

    meminfo = {}
    for line in (PROC / "meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
            meminfo[name] = int(value.split()[0]) * 1024
    memory_total = meminfo["MemTotal"]
    memory_available = meminfo["MemAvailable"]
    swap_total = meminfo["SwapTotal"]
    swap_free = meminfo["SwapFree"]
    disk = shutil.disk_usage("/")
    return {
        "schema_version": 1,
        "generated_at": sampled_at.isoformat(),
        "cpu": {"sample_percent": cpu_percent, "sample_seconds": round(elapsed, 3)},
        "cpu_count": os.cpu_count() or len(os.sched_getaffinity(0)),
        "load_1_5_15": os.getloadavg(),
        "uptime_seconds": float((PROC / "uptime").read_text().split()[0]),
        "memory": {
            "total_bytes": memory_total,
            "available_bytes": memory_available,
            "used_bytes": memory_total - memory_available,
        },
        "swap": {
            "total_bytes": swap_total,
            "free_bytes": swap_free,
            "used_bytes": swap_total - swap_free,
        },
        "root_disk": {
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
        },
        "network": network,
        "services": _services(),
    }


def publish_snapshot(snapshot: dict, output: Path = OUTPUT) -> None:
    """Replace the existing snapshot atomically after writing a complete file.

    Args:
        snapshot: Host data obtained from the collector.
        output: Path in the host directory mounted into AstrBot.
    """
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, prefix=".status-", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(snapshot, stream, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    publish_snapshot(collect_snapshot())
