from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from astrbot.core.db import BaseDatabase

LOCAL_TIME = ZoneInfo("Asia/Shanghai")
SNAPSHOT_PATH = Path("/run/astrbot-host-status/server-status.json")
STALE_SECONDS = 90
SERVICE_NAMES = ("astrbot", "napcat")
MONTHLY_BUDGET_USD = Decimal("40.00")

# Standard paid USD per million tokens, aligned with infra/monitoring/collector.py:
# https://aistudio.google.com/docs/pricing#gemini-4-hydrogen
# https://aistudio.google.com/docs/pricing#gemini-2.5-flash-preview-tts
# https://aistudio.google.com/docs/models/gemini-nano-banana-3#pricing
# Floating aliases such as gemini-flash-latest deliberately have no assumed price.
TOKEN_PRICES = {
    "gemini-helium": (Decimal("1.50"), Decimal("0.075"), Decimal("7.50")),
    "gemini-4-hydrogen": (Decimal("1.50"), Decimal("0.075"), Decimal("7.50")),
    "gemini-4-neon": (Decimal("3.00"), Decimal("0.15"), Decimal("15.00")),
    "gemini-3.8-flash-tts": (Decimal("0.50"), None, Decimal("9.00")),
    "gemini-2.5-flash-preview-tts": (Decimal("0.50"), None, Decimal("10.00")),
    "gemini-nano-banana-3": (Decimal("1.50"), None, Decimal("7.50")),
}
# The ledger combines text/thinking/image output; retain its price range.
OUTPUT_UPPER_PRICES = {"gemini-nano-banana-3": Decimal("30.00")}


@dataclass
class UsageTotals:
    """Request attempts, reported tokens and their standard-price estimate."""

    attempts: int = 0
    completed: int = 0
    failed: int = 0
    aborted: int = 0
    unknown_usage: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    estimated_usd: Decimal = Decimal(0)
    estimated_usd_extra: Decimal = Decimal(0)
    unpriced_requests: int = 0

    def add(self, bucket) -> None:
        self.attempts += bucket.attempts
        if bucket.status == "completed":
            self.completed += bucket.attempts
        elif bucket.status == "error":
            self.failed += bucket.attempts
        elif bucket.status == "aborted":
            self.aborted += bucket.attempts
        self.unknown_usage += bucket.unknown_usage
        self.input_tokens += bucket.other_tokens + bucket.cached_tokens
        self.cached_tokens += bucket.cached_tokens
        self.output_tokens += bucket.output_tokens
        model = (bucket.provider_model or "").removeprefix("models/")
        price = TOKEN_PRICES.get(model)
        if price is None or (bucket.cached_tokens and price[1] is None):
            self.unpriced_requests += bucket.attempts
        else:
            self.estimated_usd += (
                bucket.other_tokens * price[0]
                + bucket.cached_tokens * (price[1] or Decimal(0))
                + bucket.output_tokens * price[2]
            ) / 1_000_000
            self.estimated_usd_extra += (
                bucket.output_tokens * (OUTPUT_UPPER_PRICES.get(model, price[2]) - price[2])
            ) / 1_000_000


@dataclass
class UsageWindow:
    """Usage in local calendar windows, each ending now."""

    today: UsageTotals = field(default_factory=UsageTotals)
    seven_days: UsageTotals = field(default_factory=UsageTotals)
    month: UsageTotals = field(default_factory=UsageTotals)


@dataclass
class UsageReport:
    """Current request totals; historical per-turn rows stay separate."""

    local_date: str
    requests: UsageWindow = field(default_factory=UsageWindow)
    models: dict[tuple[str, str], UsageWindow] = field(default_factory=dict)
    legacy_turns: UsageWindow = field(default_factory=UsageWindow)


async def read_usage(db: BaseDatabase, *, now: datetime | None = None) -> UsageReport:
    """Aggregate the request ledger with Beijing day/week/month boundaries."""
    from sqlalchemy import case, func, or_, select

    from astrbot.core.db.chat_usage import chat_usage

    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(LOCAL_TIME)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)

    def utc_naive(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    today = utc_naive(midnight)
    week_start = utc_naive(midnight - timedelta(days=6))
    month_start = utc_naive(midnight.replace(day=1))
    end = utc_naive(now)
    usage = chat_usage.c
    is_today = (usage.created_at >= today).label("is_today")
    is_week = (usage.created_at >= week_start).label("is_week")
    is_month = (usage.created_at >= month_start).label("is_month")
    incomplete_usage = or_(
        usage.token_input_other.is_(None),
        usage.token_input_cached.is_(None),
        usage.token_output.is_(None),
    )
    query = (
        select(
            usage.is_request,
            usage.provider_id,
            usage.provider_model,
            usage.status,
            is_today,
            is_week,
            is_month,
            func.count().label("attempts"),
            func.sum(case((incomplete_usage, 1), else_=0)).label("unknown_usage"),
            func.coalesce(func.sum(usage.token_input_other), 0).label("other_tokens"),
            func.coalesce(func.sum(usage.token_input_cached), 0).label("cached_tokens"),
            func.coalesce(func.sum(usage.token_output), 0).label("output_tokens"),
        )
        .where(usage.created_at >= min(week_start, month_start), usage.created_at <= end)
        .group_by(
            usage.is_request,
            usage.provider_id,
            usage.provider_model,
            usage.status,
            is_today,
            is_week,
            is_month,
        )
    )
    report = UsageReport(local_now.date().isoformat())
    async with db.get_db(consistent_read=True) as session:
        for bucket in await session.execute(query):
            windows = (report.legacy_turns,)
            if bucket.is_request:
                key = (bucket.provider_id or "未知来源", bucket.provider_model or "未知模型")
                windows = (report.requests, report.models.setdefault(key, UsageWindow()))
            for window in windows:
                if bucket.is_today:
                    window.today.add(bucket)
                if bucket.is_week:
                    window.seven_days.add(bucket)
                if bucket.is_month:
                    window.month.add(bucket)
    return report


def _progress(percent: float) -> str:
    filled = max(0, min(10, math.floor(percent / 10 + 0.5)))
    return f"{'▰' * filled}{'▱' * (10 - filled)} {percent:.1f}%"


def _cost(totals: UsageTotals) -> str:
    if totals.attempts and totals.unpriced_requests == totals.attempts:
        return "费用待定价"
    partial = "（部分）" if totals.unknown_usage or totals.unpriced_requests else ""
    amount = f"≈${totals.estimated_usd:.4f}"
    if totals.estimated_usd_extra:
        amount += f"–${totals.estimated_usd + totals.estimated_usd_extra:.4f}"
    return amount + partial


def _token_summary(totals: UsageTotals) -> str:
    return f"Token {totals.input_tokens + totals.output_tokens:,} · {_cost(totals)}"


def _monthly_budget_lines(totals: UsageTotals) -> list[str]:
    if totals.attempts and totals.unpriced_requests == totals.attempts:
        return [f"月预算 ${MONTHLY_BUDGET_USD:.2f} · 用量待定价"]
    if (totals.attempts and totals.unknown_usage == totals.attempts
            and not (totals.input_tokens + totals.output_tokens)):
        return [f"月预算 ${MONTHLY_BUDGET_USD:.2f} · 用量不完整"]
    used = totals.estimated_usd + totals.estimated_usd_extra
    notes = []
    if totals.estimated_usd_extra:
        notes.append("按上限")
    if totals.unknown_usage or totals.unpriced_requests:
        notes.append("部分估算")
    note = f"（{'，'.join(notes)}）" if notes else ""
    return [
        f"月预算 ${used:.4f} / ${MONTHLY_BUDGET_USD:.2f}",
        _progress(float(used / MONTHLY_BUDGET_USD * 100)) + note,
    ]


def render_usage(report: UsageReport) -> str:
    """Render compact usage and USD estimates without implying an account bill."""
    lines = [f"API 用量 · {report.local_date}（北京时间）"]
    for label, totals in (
        ("今日", report.requests.today),
        ("近 7 日", report.requests.seven_days),
        ("本月", report.requests.month),
    ):
        lines.extend((
            "", f"【{label}】", _token_summary(totals),
            f"入 {totals.input_tokens:,} / 出 {totals.output_tokens:,} / 缓存 {totals.cached_tokens:,}",
        ))
        if totals.attempts:
            lines.extend((
                f"请求 {totals.attempts:,} · 成功率",
                _progress(totals.completed / totals.attempts * 100),
            ))
        else:
            lines.append("请求 0 · 暂无请求")
        details = []
        if totals.failed:
            details.append(f"失败 {totals.failed:,}")
        if totals.aborted:
            details.append(f"中断 {totals.aborted:,}")
        other = totals.attempts - totals.completed - totals.failed - totals.aborted
        if other:
            details.append(f"其他状态 {other:,}")
        if totals.unknown_usage:
            details.append(f"Token 缺失 {totals.unknown_usage:,} 次")
        if totals.unpriced_requests:
            details.append(f"未定价 {totals.unpriced_requests:,} 次")
        if details:
            lines.append(" · ".join(details))
        if label == "本月":
            lines.extend(_monthly_budget_lines(totals))

    model_rows = sorted(
        ((key, window) for key, window in report.models.items() if window.month.attempts),
        key=lambda item: (-item[1].month.attempts, item[0]),
    )
    if model_rows:
        lines.extend(("", "【模型 · 本月】"))
        for (provider, model), stats in model_rows[:3]:
            lines.extend((" ".join(model.split())[:64], _token_summary(stats.month)))
        if len(model_rows) > 3:
            lines.append(f"另 {len(model_rows) - 3} 项已计入总量")

    legacy = report.legacy_turns
    if legacy.month.attempts or legacy.seven_days.attempts:
        lines.extend((
            "", "历史对话另计（未并入请求及费用）",
            f"近 7 日 {legacy.seven_days.input_tokens + legacy.seven_days.output_tokens:,} / "
            f"本月 {legacy.month.input_tokens + legacy.month.output_tokens:,} Token",
        ))
    if report.requests.month.estimated_usd_extra or report.requests.seven_days.estimated_usd_extra:
        lines.extend(("", "生图输出未分文字/图像，费用显示区间。"))
    lines.extend((
        "", "缓存已含在输入；近 7 日含今天；不含旁路 TTS 合成。",
        "按标准付费价折算，未扣免费额度；其他费用以账单为准。",
        "https://aistudio.google.com/billing",
    ))
    return "\n".join(lines)


@dataclass(frozen=True)
class ByteUsage:
    """A host resource with separate capacity and consumption."""

    total_bytes: int
    used_bytes: int
    available_bytes: int


@dataclass(frozen=True)
class ServiceStatus:
    """Docker lifecycle data for one configured container."""

    status: str
    started_at: datetime | None
    restart_count: int


@dataclass(frozen=True)
class NetworkUsage:
    """Default-route interface counters and rates measured on the host."""

    interface: str
    received_bytes: int
    sent_bytes: int
    received_bytes_per_second: float | None
    sent_bytes_per_second: float | None


@dataclass(frozen=True)
class HostSnapshot:
    """Versioned metrics from the host-only collector."""

    generated_at: datetime
    cpu_percent: float | None
    sample_seconds: float
    cpu_count: int
    load_1_5_15: tuple[float, float, float]
    uptime_seconds: float
    memory: ByteUsage
    swap: ByteUsage
    root_disk: ByteUsage
    services: dict[str, ServiceStatus | None]
    network: NetworkUsage | None


def _number(value, *, integer: bool = False) -> float | int:
    if type(value) not in (float, int) or value < 0 or not math.isfinite(value):
        raise ValueError("Expected a finite nonnegative number")
    if integer and type(value) is not int:
        raise ValueError("Expected an integer")
    return value


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Expected an offset-aware timestamp")
    return parsed


def _byte_usage(data: dict, available: str) -> ByteUsage:
    total = _number(data["total_bytes"], integer=True)
    used = _number(data["used_bytes"], integer=True)
    free = _number(data[available], integer=True)
    if used + free > total:
        raise ValueError("Inconsistent capacity breakdown")
    return ByteUsage(total, used, free)


def _optional_rate(value) -> float | None:
    return None if value is None else _number(value)


def _read_snapshot(path: Path) -> HostSnapshot:
    data = json.loads(path.read_text(encoding="utf-8"))
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("Unknown host status schema")
    cpu = data["cpu"]
    cpu_percent = _optional_rate(cpu["sample_percent"])
    sample_seconds = _number(cpu["sample_seconds"])
    cpu_count = _number(data["cpu_count"], integer=True)
    loads = tuple(_number(load) for load in data["load_1_5_15"])
    if (cpu_percent is not None and cpu_percent > 100) or not sample_seconds:
        raise ValueError("Invalid CPU sample")
    if not cpu_count or len(loads) != 3:
        raise ValueError("Invalid host capacity")
    services = {}
    for name in SERVICE_NAMES:
        service = data["services"][name]
        status = None
        if service is not None:
            if service["status"] not in {
                "created", "restarting", "running", "removing", "paused", "exited", "dead"
            }:
                raise ValueError("Invalid Docker status")
            started = service["started_at"]
            status = ServiceStatus(
                service["status"],
                None if started is None else _timestamp(started),
                _number(service["restart_count"], integer=True),
            )
        services[name] = status
    network = data["network"]
    network_usage = None
    if network is not None:
        interface = network["interface"]
        if not isinstance(interface, str) or not interface or len(interface) > 15:
            raise ValueError("Invalid network interface")
        if any(not char.isalnum() and char not in "._-" for char in interface):
            raise ValueError("Invalid network interface")
        if network["counter_scope"] != "since_interface_counter_reset":
            raise ValueError("Unknown network counter scope")
        network_usage = NetworkUsage(
            interface,
            _number(network["received_bytes"], integer=True),
            _number(network["sent_bytes"], integer=True),
            _optional_rate(network["received_bytes_per_second"]),
            _optional_rate(network["sent_bytes_per_second"]),
        )
    return HostSnapshot(
        generated_at=_timestamp(data["generated_at"]),
        cpu_percent=cpu_percent,
        sample_seconds=sample_seconds,
        cpu_count=cpu_count,
        load_1_5_15=loads,
        uptime_seconds=_number(data["uptime_seconds"]),
        memory=_byte_usage(data["memory"], "available_bytes"),
        swap=_byte_usage(data["swap"], "free_bytes"),
        root_disk=_byte_usage(data["root_disk"], "free_bytes"),
        services=services,
        network=network_usage,
    )


def _format_bytes(value: int | float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    raise AssertionError("Byte unit list is empty")


def _capacity_lines(label: str, usage: ByteUsage) -> list[str]:
    if not usage.total_bytes:
        state = "未启用" if label == "交换" else "容量不可用"
        return [f"{label} {state}"]
    percent = usage.used_bytes / usage.total_bytes * 100
    return [
        f"{label} {_progress(percent)}",
        f"已用 {_format_bytes(usage.used_bytes)} / {_format_bytes(usage.total_bytes)}",
    ]


def render_host_status(
    path: Path = SNAPSHOT_PATH, *, now: datetime | None = None
) -> str:
    """Read and format the host status snapshot.

    Args:
        path: Collector snapshot mounted read-only into AstrBot.
        now: Aware time used to check staleness. Defaults to the current time.

    Returns:
        Plain-text reply or a clear unavailable reason.
    """
    try:
        snapshot = _read_snapshot(path)
        age = ((now or datetime.now(timezone.utc)) - snapshot.generated_at).total_seconds()
    except FileNotFoundError:
        return "宿主机状态暂不可用：尚无采集快照。"
    except OSError:
        return "宿主机状态暂不可用：无法读取采集快照。"
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return "宿主机状态暂不可用：采集快照格式无效。"
    if age < -5:
        return "宿主机状态暂不可用：采集快照时间异常。"

    sampled = snapshot.generated_at.astimezone(LOCAL_TIME).strftime("%m-%d %H:%M:%S")
    freshness = (
        f"快照已过期（{int(age)} 秒前）"
        if age > STALE_SECONDS else f"快照 {max(0, int(age))} 秒前"
    )
    cpu = "暂不可用" if snapshot.cpu_percent is None else _progress(snapshot.cpu_percent)
    load = " / ".join(f"{value:.2f}" for value in snapshot.load_1_5_15)
    hours, minutes = divmod(int(snapshot.uptime_seconds) // 60, 60)
    days, hours = divmod(hours, 24)
    memory, swap, root = snapshot.memory, snapshot.swap, snapshot.root_disk
    lines = [
        "宿主机状态",
        f"{sampled} · 北京时间",
        freshness,
        "每 30 秒刷新",
        "", "【资源占用】",
        f"CPU {cpu}",
        f"{snapshot.cpu_count} 核 · {snapshot.sample_seconds:.1f} 秒采样",
        *_capacity_lines("内存", memory),
        f"可用 {_format_bytes(memory.available_bytes)}",
        *_capacity_lines("交换", swap),
        *_capacity_lines("磁盘", root),
        f"根分区空闲 {_format_bytes(root.available_bytes)}",
        "", "【运行情况】",
        f"运行 {days} 天 {hours} 小时 {minutes} 分",
        "负载 · 1 / 5 / 15 分钟",
        load,
        "", "【宿主机流量】",
    ]
    network = snapshot.network
    if network is None:
        lines.append("默认网卡流量 暂不可用")
    else:
        lines.extend(
            (
                f"默认网卡 {network.interface}",
                f"累计接收 {_format_bytes(network.received_bytes)}",
                f"累计发送 {_format_bytes(network.sent_bytes)}",
                "自网卡计数器重置起累计",
            )
        )
        received = network.received_bytes_per_second
        sent = network.sent_bytes_per_second
        if received is None or sent is None:
            lines.append("网卡采样速率 暂不可用")
        else:
            lines.extend(
                (
                    f"近 {snapshot.sample_seconds:.1f} 秒平均速率",
                    f"接收 {_format_bytes(received)}/s",
                    f"发送 {_format_bytes(sent)}/s",
                )
            )
    lines.extend(("套餐与账单流量以云控制台为准", "", "【服务】"))
    for name, service in snapshot.services.items():
        if service is None:
            lines.append(f"{name} 状态暂不可用")
            continue
        started = (
            "未记录启动时间"
            if service.started_at is None
            else f"启动于 {service.started_at.astimezone(LOCAL_TIME):%m-%d %H:%M:%S}"
        )
        lines.extend((f"{name} {service.status} · 重启 {service.restart_count} 次", started))
    return "\n".join(lines)
