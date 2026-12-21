from __future__ import annotations

import calendar
import dataclasses
from datetime import datetime, timedelta, timezone, tzinfo
import re
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_TZ_NAME = "Asia/Shanghai"
MIN_OPTIONS = 2
MAX_OPTIONS = 20
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 60 * 24 * 30  # 30 days
MAX_TITLE_LEN = 120
MAX_OPTION_LEN = 80

_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９：｜，／＋－　",
    "0123456789:|,/+-\x20",
)

_CN_WEEKDAY_TO_CRON = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "日": 0,
    "天": 0,
}

_CRON_DOW_NAMES = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

_CRON_DOW_CN = {
    0: "日",
    1: "一",
    2: "二",
    3: "三",
    4: "四",
    5: "五",
    6: "六",
}

_EXPLICIT_OPTION_KEY_RE = re.compile(
    r"^\s*(\d{1,2})(?:"
    r"\s*[:：、\)\）]\s*"
    r"|\s*\.\s+(?=\S)"
    r"|\.(?=[^\d\s])"
    r"|\s+[-—–]\s*"
    r"|[-—–](?=[^\d\s])"
    r")(.+)$"
)
_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(天|日|d|day|days|小时|时|h|hr|hrs|hour|hours|分钟|分|m|min|mins|minute|minutes)",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_YMD_HM_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})$")
_MD_HM_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})$")
_DAY_OFFSET_HM_RE = re.compile(r"^(今天|今日|明天|明日|后天)\s*(\d{1,2}):(\d{2})$")
_DAILY_RE = re.compile(r"^(每天|每日|工作日|周末)\s*(\d{1,2}):(\d{2})$")
_WEEKLY_RE = re.compile(
    r"^(?:每)?(?:周|星期)([一二三四五六日天,、，\s]+?)\s+(\d{1,2}):(\d{2})$"
)
_WEEKLY_TIGHT_RE = re.compile(
    r"^(?:每)?(?:周|星期)([一二三四五六日天]+)\s*(\d{1,2}):(\d{2})$"
)
_MULTI_FLAG_RE = re.compile(
    r"^(?:多选|multi)(?:\s*(?:最多)?\s*(\d+)\s*(?:项|个)?)?$", re.IGNORECASE
)
_MAX_CHOICE_FLAG_RE = re.compile(r"^最多(?:选)?\s*(\d+)\s*(?:项|个)?$")
_SINGLE_FLAG_RE = re.compile(r"^(?:单选|single)$", re.IGNORECASE)
_DURATION_FLAG_RE = re.compile(r"^(?:时长|持续|有效|duration)\s*[:=]?\s*(.+)$", re.IGNORECASE)
_DEADLINE_FLAG_RE = re.compile(r"^(?:截止|结束|到|end|deadline)\s*[:=]?\s*(.+)$", re.IGNORECASE)
_REMIND_FLAG_RE = re.compile(
    r"^(?:提前提醒|提醒|催票|remind)\s*[:=]?\s*(.+)$", re.IGNORECASE
)
_NO_REMIND_FLAG_RE = re.compile(r"^(?:不提醒|无提醒|关闭提醒|no-remind)$", re.IGNORECASE)
_VOTE_SPLIT_RE = re.compile(r"[\s,、/+]+")
_CONTROL_CHARS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")


def normalize_text(text: str) -> str:
    return (text or "").translate(_FULLWIDTH_TRANS).strip()


def resolve_tz(tz_name: str | None) -> tzinfo:
    name = (tz_name or DEFAULT_TZ_NAME).strip() or DEFAULT_TZ_NAME
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        if name in ("Asia/Shanghai", "Asia/Chongqing", "PRC", "CST"):
            return timezone(timedelta(hours=8))
        return timezone.utc


def sanitize_display_name(
    card: str | None = None,
    nickname: str | None = None,
    fallback: str = "群成员",
    max_len: int = 24,
) -> str:
    """Prefer group card (群昵称), then QQ nickname; never expose raw QQ numbers."""
    for raw in (card, nickname):
        if raw is None:
            continue
        cleaned = _CONTROL_CHARS_RE.sub(" ", str(raw)).strip()
        if cleaned:
            if len(cleaned) > max_len:
                return cleaned[: max_len - 1] + "…"
            return cleaned
    return fallback


@dataclasses.dataclass(frozen=True)
class VoteConfig:
    enabled: bool = True
    timezone: str = DEFAULT_TZ_NAME
    default_duration_minutes: int = 120
    default_remind_before_minutes: int = 60
    allow_non_admin_create: bool = True
    enable_llm_tools: bool = True
    ignored_user_ids: tuple[str, ...] = ()
    max_at_per_message: int = 25
    scheduler_poll_seconds: int = 15
    misfire_grace_minutes: int = 15

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "VoteConfig":
        raw = dict(data or {})
        enabled = bool(raw.get("enabled", True))
        tz_name = str(raw.get("timezone") or DEFAULT_TZ_NAME).strip() or DEFAULT_TZ_NAME

        def _clamp_int(key: str, default: int, lo: int, hi: int) -> int:
            try:
                val = int(raw.get(key, default))
            except (TypeError, ValueError):
                val = default
            return max(lo, min(hi, val))

        ignored_raw = raw.get("ignored_user_ids") or ()
        ignored: list[str] = []
        if isinstance(ignored_raw, str):
            ignored_raw = re.split(r"[\s,，;；]+", ignored_raw)
        if isinstance(ignored_raw, Iterable):
            for item in ignored_raw:
                s = str(item).strip()
                if s and s not in ignored:
                    ignored.append(s)

        return cls(
            enabled=enabled,
            timezone=tz_name,
            default_duration_minutes=_clamp_int(
                "default_duration_minutes", 120, MIN_DURATION_MINUTES, MAX_DURATION_MINUTES
            ),
            default_remind_before_minutes=_clamp_int(
                "default_remind_before_minutes", 60, 0, MAX_DURATION_MINUTES
            ),
            allow_non_admin_create=bool(raw.get("allow_non_admin_create", True)),
            enable_llm_tools=bool(raw.get("enable_llm_tools", True)),
            ignored_user_ids=tuple(ignored),
            max_at_per_message=_clamp_int("max_at_per_message", 25, 1, 50),
            scheduler_poll_seconds=_clamp_int("scheduler_poll_seconds", 15, 5, 60),
            misfire_grace_minutes=_clamp_int("misfire_grace_minutes", 15, 1, 120),
        )

    def tz(self) -> tzinfo:
        return resolve_tz(self.timezone)


@dataclasses.dataclass(frozen=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    @classmethod
    def parse(cls, expr: str) -> "CronSpec":
        parts = normalize_text(expr).split()
        if len(parts) != 5:
            raise ValueError("Cron 表达式必须为 5 段：分 时 日 月 周")
        min_s, hour_s, dom_s, mon_s, dow_s = parts
        minutes = _parse_cron_field(min_s, 0, 59)
        hours = _parse_cron_field(hour_s, 0, 23)
        doms = _parse_cron_field(dom_s, 1, 31)
        months = _parse_cron_field(mon_s, 1, 12)
        dows = _parse_cron_dow(dow_s)
        return cls(
            minutes=frozenset(minutes),
            hours=frozenset(hours),
            doms=frozenset(doms),
            months=frozenset(months),
            dows=frozenset(dows),
            dom_wildcard=(dom_s == "*"),
            dow_wildcard=(dow_s == "*"),
        )

    def day_matches(self, dt: datetime) -> bool:
        # Python weekday(): Mon=0..Sun=6 -> cron dow: Sun=0, Mon=1..Sat=6
        cron_dow = (dt.weekday() + 1) % 7
        dom_ok = dt.day in self.doms
        dow_ok = cron_dow in self.dows
        if self.dom_wildcard and self.dow_wildcard:
            return True
        if self.dom_wildcard:
            return dow_ok
        if self.dow_wildcard:
            return dom_ok
        return dom_ok or dow_ok

    def next_after(self, after: datetime) -> datetime:
        """Return the earliest datetime strictly after ``after`` matching this cron."""
        if after.tzinfo is None:
            raise ValueError("after datetime must be timezone-aware")
        candidate = (after.replace(second=0, microsecond=0) + timedelta(minutes=1))
        limit_year = candidate.year + 5

        while candidate.year <= limit_year:
            if candidate.month not in self.months:
                next_months = [m for m in sorted(self.months) if m > candidate.month]
                if next_months:
                    candidate = candidate.replace(
                        month=next_months[0], day=1, hour=0, minute=0
                    )
                else:
                    candidate = candidate.replace(
                        year=candidate.year + 1,
                        month=min(self.months),
                        day=1,
                        hour=0,
                        minute=0,
                    )
                continue

            if not self.day_matches(candidate):
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if candidate.hour not in self.hours:
                next_hours = [h for h in sorted(self.hours) if h > candidate.hour]
                if next_hours:
                    candidate = candidate.replace(hour=next_hours[0], minute=0)
                else:
                    candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if candidate.minute not in self.minutes:
                next_mins = [m for m in sorted(self.minutes) if m > candidate.minute]
                if next_mins:
                    candidate = candidate.replace(minute=next_mins[0])
                else:
                    candidate = (candidate + timedelta(hours=1)).replace(minute=0)
                continue

            return candidate

        raise ValueError("无法在未来 5 年内计算出该 Cron 的下一次触发时间")


def _parse_cron_field(field: str, lo: int, hi: int) -> set[int]:
    result: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"无效的 Cron 字段：{field}")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) <= 0:
                raise ValueError(f"无效的 Cron 步长：{field}")
            step = int(step_s)
        else:
            base = part

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a_s, b_s = base.split("-", 1)
            if not (a_s.isdigit() and b_s.isdigit()):
                raise ValueError(f"无效的 Cron 范围：{field}")
            start, end = int(a_s), int(b_s)
            if start < lo or end > hi or start > end:
                raise ValueError(f"Cron 范围越界：{field}")
        else:
            if not base.isdigit():
                raise ValueError(f"无效的 Cron 数值：{field}")
            val = int(base)
            if val < lo or val > hi:
                raise ValueError(f"Cron 数值越界：{field}")
            start, end = val, hi if "/" in part else val

        result.update(range(start, end + 1, step))

    if not result:
        raise ValueError(f"空的 Cron 字段：{field}")
    return result


def _parse_cron_dow(field: str) -> set[int]:
    lowered = field.lower()
    for name, num in _CRON_DOW_NAMES.items():
        lowered = re.sub(rf"\b{name}\b", str(num), lowered)
    raw = _parse_cron_field(lowered, 0, 7)
    return {0 if v == 7 else v for v in raw}


def next_cron_time(expr: str, after: datetime) -> datetime:
    return CronSpec.parse(expr).next_after(after)


def parse_duration_minutes(text: str) -> int | None:
    s = normalize_text(text)
    if not s:
        return None
    if s.isdigit():
        return int(s)
    matches = list(_DURATION_TOKEN_RE.finditer(s))
    if not matches:
        return None
    # Reject leftover non-whitespace junk so random phrases don't parse as durations
    consumed = _DURATION_TOKEN_RE.sub("", s).strip()
    if consumed:
        return None
    total = 0.0
    for m in matches:
        num = float(m.group(1))
        unit = m.group(2).lower()
        if unit in ("天", "日", "d", "day", "days"):
            total += num * 24 * 60
        elif unit in ("小时", "时", "h", "hr", "hrs", "hour", "hours"):
            total += num * 60
        else:
            total += num
    minutes = int(round(total))
    return minutes if minutes >= 0 else None


def _validate_hm(hour: int, minute: int) -> tuple[int, int]:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"无效的时间：{hour:02d}:{minute:02d}")
    return hour, minute


def parse_deadline_datetime(
    text: str, start_dt: datetime
) -> tuple[datetime, str | None]:
    """Parse a deadline expression relative to ``start_dt``.

    Returns ``(end_dt, end_clock)`` where ``end_clock`` is ``"HH:MM"`` when the
    user gave a bare daily clock time (handy for recurring schedules).
    """
    s = normalize_text(text)
    tz = start_dt.tzinfo

    m = _CLOCK_RE.match(s)
    if m:
        hh, mm = _validate_hm(int(m.group(1)), int(m.group(2)))
        end_dt = start_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        return end_dt, f"{hh:02d}:{mm:02d}"

    m = _DAY_OFFSET_HM_RE.match(s)
    if m:
        day_word = m.group(1)
        hh, mm = _validate_hm(int(m.group(2)), int(m.group(3)))
        offset = 0 if day_word in ("今天", "今日") else (1 if day_word in ("明天", "明日") else 2)
        base = start_dt + timedelta(days=offset)
        end_dt = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return end_dt, None

    m = _YMD_HM_RE.match(s)
    if m:
        yr, mo, dy, hh, mm = (int(m.group(i)) for i in range(1, 6))
        _validate_hm(hh, mm)
        return datetime(yr, mo, dy, hh, mm, tzinfo=tz), None

    m = _MD_HM_RE.match(s)
    if m:
        mo, dy, hh, mm = (int(m.group(i)) for i in range(1, 5))
        _validate_hm(hh, mm)
        year = start_dt.year
        # Handle leap day safely
        max_day = calendar.monthrange(year, mo)[1]
        if dy > max_day:
            raise ValueError(f"无效的日期：{mo:02d}-{dy:02d}")
        end_dt = datetime(year, mo, dy, hh, mm, tzinfo=tz)
        if end_dt <= start_dt:
            next_year = year + 1
            if dy <= calendar.monthrange(next_year, mo)[1]:
                end_dt = datetime(next_year, mo, dy, hh, mm, tzinfo=tz)
        return end_dt, None

    raise ValueError(
        f"无法识别截止时间「{text}」，支持如：18:00、今天 21:00、明天 10:00、12-25 18:00、2026-12-25 18:00"
    )


def compute_end_from_clock(start_dt: datetime, end_clock: str) -> datetime:
    hh_s, mm_s = end_clock.split(":", 1)
    hh, mm = _validate_hm(int(hh_s), int(mm_s))
    end_dt = start_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return end_dt


@dataclasses.dataclass(frozen=True)
class ParsedSchedule:
    schedule_kind: str  # "once" | "cron"
    cron_expr: str | None
    next_run_at: datetime
    label: str


def parse_schedule_spec(spec: str, now: datetime) -> ParsedSchedule:
    """Parse Chinese natural schedule expressions or standard 5-field cron."""
    s = normalize_text(spec)
    if not s:
        raise ValueError("请填写定时规则，例如：每天 11:00、工作日 09:30、每周五 17:00、明天 09:00 或 5 段 Cron")

    # 1. Daily / weekday / weekend
    m = _DAILY_RE.match(s)
    if m:
        kind, hh_s, mm_s = m.group(1), m.group(2), m.group(3)
        hh, mm = _validate_hm(int(hh_s), int(mm_s))
        if kind in ("每天", "每日"):
            cron = f"{mm} {hh} * * *"
            label = f"每天 {hh:02d}:{mm:02d}"
        elif kind == "工作日":
            cron = f"{mm} {hh} * * 1-5"
            label = f"工作日 {hh:02d}:{mm:02d}"
        else:
            cron = f"{mm} {hh} * * 6,0"
            label = f"周末 {hh:02d}:{mm:02d}"
        return ParsedSchedule("cron", cron, next_cron_time(cron, now), label)

    # 2. Weekly (e.g. 每周五 17:00 / 每周一三五 09:30 / 每周一,周三 10:00)
    m = _WEEKLY_RE.match(s) or _WEEKLY_TIGHT_RE.match(s)
    if m:
        days_raw, hh_s, mm_s = m.group(1), m.group(2), m.group(3)
        hh, mm = _validate_hm(int(hh_s), int(mm_s))
        dows: list[int] = []
        for ch in days_raw:
            if ch in _CN_WEEKDAY_TO_CRON:
                d = _CN_WEEKDAY_TO_CRON[ch]
                if d not in dows:
                    dows.append(d)
        if not dows:
            raise ValueError(f"无法识别星期规则：{spec}")
        dow_str = ",".join(str(d) for d in dows)
        cron = f"{mm} {hh} * * {dow_str}"
        cn_days = "、".join(_CRON_DOW_CN[d] for d in dows)
        label = f"每周{cn_days} {hh:02d}:{mm:02d}"
        return ParsedSchedule("cron", cron, next_cron_time(cron, now), label)

    # 3. Standard 5-field cron
    if len(s.split()) == 5:
        nxt = next_cron_time(s, now)
        return ParsedSchedule("cron", s, nxt, f"Cron({s})")

    # 4. One-time datetime (今天/明天/YYYY-MM-DD HH:MM/MM-DD HH:MM/HH:MM)
    run_dt, _ = parse_deadline_datetime(s, now)
    if run_dt <= now:
        raise ValueError(f"定时时间「{s}」已过期，请指定未来的时间")
    label = f"一次性 {run_dt.strftime('%Y-%m-%d %H:%M')}"
    return ParsedSchedule("once", None, run_dt, label)


@dataclasses.dataclass(frozen=True)
class PollOption:
    key: int
    label: str

    def to_dict(self) -> dict[str, Any]:
        return {"key": int(self.key), "label": str(self.label)}


def serialize_options(options: Sequence[PollOption]) -> list[dict[str, Any]]:
    return [opt.to_dict() for opt in options]


def deserialize_options(raw: Sequence[Any]) -> tuple[PollOption, ...]:
    """Load PollOption list, backward-compatible with legacy list[str] rows."""
    result: list[PollOption] = []
    used_keys: set[int] = set()
    next_key = 1
    for item in raw:
        if isinstance(item, PollOption):
            opt = item
        elif isinstance(item, Mapping) and "key" in item and "label" in item:
            opt = PollOption(key=int(item["key"]), label=str(item["label"]))
        else:
            while next_key in used_keys:
                next_key += 1
            opt = PollOption(key=next_key, label=str(item))
            next_key += 1
        used_keys.add(opt.key)
        result.append(opt)
    return tuple(result)


def parse_option_entries(raw_options: Sequence[str]) -> tuple[PollOption, ...]:
    """Parse option strings with optional custom numeric keys (e.g. '6 - 仅周六', '7: 仅周日').

    Supports non-contiguous keys (0..99). Unnumbered items auto-increment from 1
    skipping already-claimed keys.
    """
    parsed_raw: list[tuple[int | None, str]] = []
    explicit_keys: set[int] = set()

    for raw in raw_options:
        text = str(raw or "").strip()
        if not text:
            continue
        m = _EXPLICIT_OPTION_KEY_RE.match(text)
        if m:
            key = int(m.group(1))
            label = _CONTROL_CHARS_RE.sub(" ", m.group(2)).strip()
            if not label:
                raise ValueError(f"选项 {key} 的内容不能为空")
            if key < 0 or key > 99:
                raise ValueError(f"选项编号 {key} 超出范围（支持 0～99）")
            if key in explicit_keys:
                raise ValueError(f"选项编号 {key} 重复，请使用不同的数字编号")
            explicit_keys.add(key)
            parsed_raw.append((key, label))
        else:
            label = _CONTROL_CHARS_RE.sub(" ", text).strip()
            if label:
                parsed_raw.append((None, label))

    options: list[PollOption] = []
    used_keys = set(explicit_keys)
    next_auto = 1
    for key, label in parsed_raw:
        if len(label) > MAX_OPTION_LEN:
            raise ValueError(f"选项过长（最多 {MAX_OPTION_LEN} 字）：{label[:20]}…")
        if key is None:
            while next_auto in used_keys:
                next_auto += 1
            if next_auto > 99:
                raise ValueError("自动分配选项编号超出上限（99）")
            key = next_auto
            used_keys.add(key)
            next_auto += 1
        options.append(PollOption(key=key, label=label))

    if len(options) < MIN_OPTIONS:
        raise ValueError(f"请至少提供 {MIN_OPTIONS} 个有效选项")
    if len(options) > MAX_OPTIONS:
        raise ValueError(f"选项数量过多（最多 {MAX_OPTIONS} 个）")
    return tuple(options)


@dataclasses.dataclass(frozen=True)
class PollDefinition:
    title: str
    options: tuple[PollOption, ...]
    allow_multi: bool
    max_choices: int | None
    duration_minutes: int
    ends_at: datetime | None
    end_clock: str | None
    remind_before_minutes: int


@dataclasses.dataclass(frozen=True)
class ScheduleDefinition:
    schedule: ParsedSchedule
    poll: PollDefinition


def _split_segments(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if "|" in text or "｜" in text:
        unified = text.replace("｜", "|")
        return [part.strip() for part in unified.split("|") if part.strip()]
    return [line.strip() for line in text.splitlines() if line.strip()]


def _parse_poll_segments(
    segments: Sequence[str],
    start_dt: datetime,
    cfg: VoteConfig,
    *,
    is_schedule: bool = False,
) -> PollDefinition:
    allow_multi = False
    max_choices: int | None = None
    duration_minutes: int | None = None
    explicit_ends_at: datetime | None = None
    end_clock: str | None = None
    remind_before_minutes = cfg.default_remind_before_minutes
    content_segments: list[str] = []

    for seg in segments:
        norm = normalize_text(seg)
        if not norm:
            continue
        if _NO_REMIND_FLAG_RE.match(norm):
            remind_before_minutes = 0
            continue
        if _SINGLE_FLAG_RE.match(norm):
            allow_multi = False
            max_choices = None
            continue
        m_multi = _MULTI_FLAG_RE.match(norm)
        if m_multi:
            allow_multi = True
            if m_multi.group(1):
                max_choices = int(m_multi.group(1))
            continue
        m_max = _MAX_CHOICE_FLAG_RE.match(norm)
        if m_max:
            allow_multi = True
            max_choices = int(m_max.group(1))
            continue
        m_dur = _DURATION_FLAG_RE.match(norm)
        if m_dur:
            mins = parse_duration_minutes(m_dur.group(1))
            if mins is None or mins < MIN_DURATION_MINUTES or mins > MAX_DURATION_MINUTES:
                raise ValueError(f"投票时长无效：{seg}（支持 1 分钟至 30 天）")
            duration_minutes = mins
            explicit_ends_at = None
            end_clock = None
            continue
        m_end = _DEADLINE_FLAG_RE.match(norm)
        if m_end:
            end_dt, clock = parse_deadline_datetime(m_end.group(1), start_dt)
            if end_dt <= start_dt:
                raise ValueError("截止时间必须晚于开始时间")
            mins = int(round((end_dt - start_dt).total_seconds() / 60.0))
            if mins < MIN_DURATION_MINUTES or mins > MAX_DURATION_MINUTES:
                raise ValueError("投票时长需在 1 分钟至 30 天之间")
            explicit_ends_at = end_dt
            duration_minutes = mins
            end_clock = clock
            continue
        m_rem = _REMIND_FLAG_RE.match(norm)
        if m_rem:
            rem_raw = m_rem.group(1).strip()
            if rem_raw in ("0", "无", "关", "关闭", "否"):
                remind_before_minutes = 0
            else:
                mins = parse_duration_minutes(rem_raw)
                if mins is None or mins < 0 or mins > MAX_DURATION_MINUTES:
                    raise ValueError(f"提醒提前时间无效：{seg}")
                remind_before_minutes = mins
            continue
        content_segments.append(seg.strip())

    if len(content_segments) < 1 + MIN_OPTIONS:
        raise ValueError(
            "参数不足：请至少提供标题和 2 个选项，格式如：标题 | 选项1 | 选项2"
        )

    title = _CONTROL_CHARS_RE.sub(" ", content_segments[0]).strip()
    if not title:
        raise ValueError("投票标题不能为空")
    if len(title) > MAX_TITLE_LEN:
        raise ValueError(f"投票标题过长（最多 {MAX_TITLE_LEN} 字）")

    options = parse_option_entries(content_segments[1:])

    if allow_multi:
        if max_choices is not None:
            if max_choices < 2:
                raise ValueError("多选上限至少为 2 项（单选无需开启多选）")
            if max_choices > len(options):
                max_choices = len(options)
    else:
        max_choices = 1

    final_duration = (
        duration_minutes if duration_minutes is not None else cfg.default_duration_minutes
    )
    final_ends_at = (
        None
        if is_schedule
        else (
            explicit_ends_at
            if explicit_ends_at is not None
            else start_dt + timedelta(minutes=final_duration)
        )
    )

    return PollDefinition(
        title=title,
        options=options,
        allow_multi=allow_multi,
        max_choices=max_choices,
        duration_minutes=final_duration,
        ends_at=final_ends_at,
        end_clock=end_clock,
        remind_before_minutes=remind_before_minutes,
    )


def parse_create_args(raw: str, now: datetime, cfg: VoteConfig) -> PollDefinition:
    segments = _split_segments(raw)
    return _parse_poll_segments(segments, now, cfg, is_schedule=False)


def parse_schedule_args(raw: str, now: datetime, cfg: VoteConfig) -> ScheduleDefinition:
    segments = _split_segments(raw)
    if len(segments) < 1 + 1 + MIN_OPTIONS:
        raise ValueError(
            "定时投票参数不足，格式：/投票 定时 时间规则 | 标题 | 选项1 | 选项2 [| 多选] [| 时长 2小时]"
        )
    sched = parse_schedule_spec(segments[0], now)
    poll_def = _parse_poll_segments(
        segments[1:], sched.next_run_at, cfg, is_schedule=True
    )
    return ScheduleDefinition(schedule=sched, poll=poll_def)


def compute_remind_at(
    starts_at: float, ends_at: float, remind_before_minutes: int
) -> float | None:
    """Return reminder timestamp if remind_before_minutes > 0 and leaves room after start."""
    if remind_before_minutes <= 0:
        return None
    target = ends_at - remind_before_minutes * 60.0
    # Only schedule a pre-deadline reminder if it falls strictly after poll start (+60s buffer)
    if target <= starts_at + 60.0:
        return None
    return target


@dataclasses.dataclass(frozen=True)
class VoteParseResult:
    status: str  # "ok" | "ignore" | "error"
    choices: tuple[int, ...] = ()
    error: str = ""


def parse_vote_message(
    text: str,
    valid_keys: Sequence[int] | int,
    allow_multi: bool,
    max_choices: int | None = None,
) -> VoteParseResult:
    """Parse a raw group chat message as a ballot (`1`, `6`, `1 7`, etc.).

    ``valid_keys`` may be an ordered sequence of valid integer option keys
    (supporting non-contiguous keys like ``[1, 2, 3, 6, 7]``) or an integer
    option count (interpreted as ``1..N`` for convenience).
    Non-matching or out-of-range messages return status='ignore' so ordinary
    group chat is never disrupted.
    """
    if isinstance(valid_keys, int):
        ordered_keys = tuple(range(1, valid_keys + 1))
    else:
        ordered_keys = tuple(int(k) for k in valid_keys)
    key_set = set(ordered_keys)

    norm = normalize_text(text)
    if not norm or norm.startswith("/"):
        return VoteParseResult(status="ignore")

    tokens = [tok for tok in _VOTE_SPLIT_RE.split(norm) if tok]
    if not tokens:
        return VoteParseResult(status="ignore")

    # Reject any non-digit token immediately (prevents matching normal sentences)
    if any(not tok.isdigit() for tok in tokens):
        return VoteParseResult(status="ignore")

    # Reject leading zeros like "01"/"00" or >2-digit numbers like "666"
    nums: list[int] = []
    for tok in tokens:
        if len(tok) > 2 or (len(tok) > 1 and tok.startswith("0")):
            return VoteParseResult(status="ignore")
        val = int(tok)
        if val not in key_set:
            return VoteParseResult(status="ignore")
        if val not in nums:
            nums.append(val)

    if not nums:
        return VoteParseResult(status="ignore")

    if not allow_multi:
        if len(nums) == 1:
            return VoteParseResult(status="ok", choices=(nums[0],))
        hint = format_option_keys_hint(ordered_keys)
        return VoteParseResult(
            status="error",
            error=f"当前投票为单选，请只发送 1 个选项序号（{hint}）",
        )

    if max_choices is not None and len(nums) > max_choices:
        return VoteParseResult(
            status="error",
            error=f"本投票最多选 {max_choices} 项，请重新发送序号",
        )
    return VoteParseResult(status="ok", choices=tuple(nums))


def format_dt_short(ts: float, tz: tzinfo, ref_now: datetime | None = None) -> str:
    dt = datetime.fromtimestamp(ts, tz=tz)
    if ref_now is not None and dt.date() == ref_now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def format_mode_label(allow_multi: bool, max_choices: int | None) -> str:
    if not allow_multi:
        return "单选"
    if max_choices is not None and max_choices >= 2:
        return f"多选·最多{max_choices}项"
    return "多选"


def _coerce_options(options: Sequence[PollOption | str]) -> tuple[PollOption, ...]:
    return deserialize_options(options)


def format_option_keys_hint(keys: Sequence[int]) -> str:
    if not keys:
        return ""
    if len(keys) <= 8:
        return " / ".join(str(k) for k in keys)
    is_contiguous = all(keys[i] == keys[0] + i for i in range(len(keys)))
    if is_contiguous:
        return f"{keys[0]}～{keys[-1]}"
    return " / ".join(str(k) for k in keys)


def format_options_block(
    options: Sequence[PollOption | str], indent: str = ""
) -> list[str]:
    coerced = _coerce_options(options)
    return [f"{indent}{opt.key}. {opt.label}" for opt in coerced]


def format_poll_announcement(
    *,
    poll_id: int,
    title: str,
    options: Sequence[PollOption | str],
    allow_multi: bool,
    max_choices: int | None,
    ends_at: float,
    remind_at: float | None,
    remind_before_minutes: int,
    tz: tzinfo,
    now_dt: datetime | None = None,
    is_scheduled: bool = False,
) -> str:
    coerced = _coerce_options(options)
    keys = [o.key for o in coerced]
    mode = format_mode_label(allow_multi, max_choices)
    end_str = format_dt_short(ends_at, tz, now_dt)
    num_hint = format_option_keys_hint(keys)
    kind_title = "定时群投票" if is_scheduled else "群投票"
    lines = [
        f"🗳️ {kind_title} #{poll_id}（{mode}）",
        f"投票内容：{title}",
        "",
        "选项对应：",
        *format_options_block(coerced),
        "",
    ]
    if allow_multi:
        ex1 = str(keys[0])
        ex2 = f"{keys[0]} {keys[1]}" if len(keys) >= 2 else ex1
        lines.append(
            f"投票方式：直接在群内发送对应数字（如 {ex1} 或 {ex2}，可选 {num_hint}），截止前可改票。"
        )
    else:
        lines.append(
            f"投票方式：直接在群内发送对应数字（{num_hint}）即可投票，每人一票，截止前可改票。"
        )

    tail = f"截止时间：{end_str}"
    if remind_at is not None and remind_before_minutes > 0:
        if remind_before_minutes % 60 == 0:
            rem_txt = f"{remind_before_minutes // 60} 小时"
        else:
            rem_txt = f"{remind_before_minutes} 分钟"
        tail += f"（截止前 {rem_txt}将 @ 未投票成员）"
    lines.append(tail)
    return "\n".join(lines)


def format_vote_ack(
    display_name: str,
    choices: Sequence[int],
    options: Sequence[PollOption | str],
    *,
    changed: bool,
    unchanged: bool,
) -> str:
    coerced = _coerce_options(options)
    label_by_key = {opt.key: opt.label for opt in coerced}
    chosen_text = "、".join(
        f"{k}. {label_by_key.get(k, str(k))}" for k in choices
    )
    who = sanitize_display_name(display_name)
    if unchanged:
        return f"{who} 维持：{chosen_text}"
    if changed:
        return f"{who} 已改投：{chosen_text}"
    return f"{who} 已投：{chosen_text}"


def format_reminder_text(
    *,
    poll_id: int,
    title: str,
    options: Sequence[PollOption | str],
    allow_multi: bool,
    max_choices: int | None = None,
    ends_at: float,
    remaining_minutes: int,
    tz: tzinfo,
    now_dt: datetime | None = None,
) -> str:
    coerced = _coerce_options(options)
    keys = [o.key for o in coerced]
    end_str = format_dt_short(ends_at, tz, now_dt)
    mode = format_mode_label(allow_multi, max_choices)
    num_hint = format_option_keys_hint(keys)
    if remaining_minutes >= 60 and remaining_minutes % 60 == 0:
        rem_str = f"约 {remaining_minutes // 60} 小时"
    else:
        rem_str = f"约 {max(1, remaining_minutes)} 分钟"
    ex2 = f"{keys[0]} {keys[1]}" if len(keys) >= 2 else str(keys[0])
    vote_tip = (
        f"请直接在群内发送对应数字投票（可多选，如 {ex2}，可选 {num_hint}）。"
        if allow_multi
        else f"请直接在群内发送对应数字（{num_hint}）投票。"
    )
    lines = [
        f"⏰ 投票提醒 #{poll_id}（{mode}）",
        f"投票内容：{title}",
        "",
        "选项对应：",
        *format_options_block(coerced),
        "",
        f"将于 {end_str} 截止（剩余{rem_str}），还未投票的同学{vote_tip}",
    ]
    return "\n".join(lines)


def format_poll_result(
    *,
    poll_id: int,
    title: str,
    options: Sequence[PollOption | str],
    allow_multi: bool,
    max_choices: int | None,
    ballots: Sequence[Mapping[str, Any]],
    name_map: Mapping[str, str],
    tz: tzinfo,
    ends_at: float,
    is_final: bool,
    now_dt: datetime | None = None,
) -> str:
    coerced = _coerce_options(options)
    mode = format_mode_label(allow_multi, max_choices)
    status_label = "已截止" if is_final else "进行中"
    header = f"📊 投票{status_label} #{poll_id}：{title}（{mode}）"

    voter_count = len(ballots)
    option_voters: dict[int, list[str]] = {opt.key: [] for opt in coerced}
    label_by_key = {opt.key: opt.label for opt in coerced}
    total_picks = 0

    for ballot in ballots:
        uid = str(ballot.get("user_id") or "")
        stored_name = ballot.get("display_name")
        display = sanitize_display_name(
            name_map.get(uid), stored_name, fallback="群成员"
        )
        for ch in ballot.get("choices") or ():
            ch_key = int(ch)
            if ch_key in option_voters:
                option_voters[ch_key].append(display)
                total_picks += 1

    lines = [header]
    if allow_multi:
        lines.append(f"参与人数：{voter_count} 人（共选 {total_picks} 项）")
    else:
        lines.append(f"参与人数：{voter_count} 人")

    best_count = 0
    best_keys: list[int] = []
    for opt in coerced:
        voters = option_voters[opt.key]
        cnt = len(voters)
        if cnt > best_count:
            best_count = cnt
            best_keys = [opt.key]
        elif cnt > 0 and cnt == best_count:
            best_keys.append(opt.key)

        pct = int(round(cnt * 100 / voter_count)) if voter_count > 0 else 0
        if voters:
            names_str = "、".join(voters)
            lines.append(f"{opt.key}. {opt.label}：{cnt} 票 ({pct}%) — {names_str}")
        else:
            lines.append(f"{opt.key}. {opt.label}：0 票 (0%)")

    if voter_count == 0:
        lines.append("暂无有效投票。")
    elif is_final and best_keys:
        winners = "、".join(f"{k}. {label_by_key[k]}" for k in best_keys)
        prefix = "🏆 并列最高" if len(best_keys) > 1 else "🏆 最高票"
        lines.append(f"{prefix}：{winners}（{best_count} 票）")
    elif not is_final:
        lines.append(f"截止时间：{format_dt_short(ends_at, tz, now_dt)}")

    return "\n".join(lines)
