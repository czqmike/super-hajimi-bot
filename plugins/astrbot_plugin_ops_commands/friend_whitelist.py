"""Pre-authorized friend whitelist store, command parser, and approval service.

NapCat 4.18.42 / OneBot 11 exposes no action to proactively send a friend
request, no action to list normal pending friend requests, and no push event
for the filtered doubt-request pool. This module implements an admin-managed,
expiring allowlist with versioned revocation, flag-collision detection, replay
deduplication, post-approval friend-list confirmation, and bounded/0600 JSON
persistence.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

CST = ZoneInfo("Asia/Shanghai")

DEFAULT_TTL_SECONDS = 24 * 3600
PENDING_TTL_SECONDS = 7 * 24 * 3600
PROCESSED_TTL_SECONDS = 7 * 24 * 3600
NOTIFY_COOLDOWN_SECONDS = 10 * 60
GLOBAL_NOTIFY_LIMIT = 5
GLOBAL_NOTIFY_WINDOW_SECONDS = 10 * 60
DOUBT_FETCH_COUNT = 50
RPC_TIMEOUT_SECONDS = 10.0
MAX_WHITELIST = 200
MAX_PENDING = 200
MAX_PROCESSED = 500
MAX_FLAG_OWNERS = 500
MAX_REMARK_LEN = 64
MAX_COMMENT_LEN = 120
MAX_ERROR_LEN = 160
SCHEMA_VERSION = 2

QQ_RE = re.compile(r"^[1-9][0-9]{4,11}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\r\n\t]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_SENSITIVE_NAMES = (
    r"token|access_token|secret|password|passwd|cookie|auth|authorization|"
    r"buvid|mid|session_id|apikey|api_key|comment|flag|remark"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[^\s,;\]\)}'\"]+")
_SECRET_KV_RE = re.compile(
    rf"(?i)\b({_SENSITIVE_NAMES})\s*=\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;\]\)}}\'\"]+)"
)
_SECRET_DICT_RE = re.compile(
    rf"(?i)(['\"]?(?:{_SENSITIVE_NAMES})['\"]?\s*:\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,}}\]]+)"
)

USAGE_TEXT = (
    "好友预授权白名单（仅管理员私聊）\n"
    "• /friend-whitelist <QQ号> [备注]  加入白名单（24h 有效）并立即检查待审批/过滤池\n"
    "• /friend-whitelist add <QQ号> [备注]  同上（别名：添加）\n"
    "• /friend-whitelist list  查看当前有效白名单（别名：列表）\n"
    "• /friend-whitelist del <QQ号>  移除白名单（别名：remove / rm / 删除）\n"
    "• /friend-whitelist clear  清空白名单（别名：清空）\n"
    "• /friend-whitelist pending  查看待审批缓存与 QQ 过滤池（别名：待处理）\n"
    "• /friend-whitelist scan  对全部有效白名单立即扫描待审批与过滤池（别名：sync / 扫描）\n"
    "说明：QQ/NapCat 不支持机器人主动加人，加入后请让对方主动添加机器人。"
)


class OneBotClient(Protocol):
    """Minimal async OneBot 11 client contract satisfied by ``aiocqhttp.CQHttp``."""

    async def call_action(self, action: str, **params: Any) -> Any:
        ...


NotifyCallback = Callable[[str | None, str, str], Awaitable[None]]
LogCallback = Callable[[str], None]


def _parse_finite_float(value: object, default: float | None = None) -> float | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


@dataclass(slots=True)
class WhitelistEntry:
    qq: str
    remark: str
    added_by_id: str
    added_by_umo: str
    created_at: float
    expires_at: float
    platform_id: str = ""
    version: int = 0
    awaiting_confirm: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WhitelistEntry | None:
        qq = normalize_qq(raw.get("qq"))
        if not qq:
            return None
        created_at = _parse_finite_float(raw.get("created_at"), 0.0)
        expires_at = _parse_finite_float(raw.get("expires_at"), 0.0)
        if created_at is None or expires_at is None or expires_at <= 0:
            return None
        raw_ver = raw.get("version", 0)
        version = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else 0
        return cls(
            qq=qq,
            remark=clean_single_line(raw.get("remark", ""), MAX_REMARK_LEN),
            added_by_id=clean_single_line(raw.get("added_by_id", ""), 64),
            added_by_umo=clean_single_line(raw.get("added_by_umo", ""), 160),
            created_at=created_at,
            expires_at=expires_at,
            platform_id=clean_single_line(raw.get("platform_id", ""), 64),
            version=max(0, version),
            awaiting_confirm=bool(raw.get("awaiting_confirm", False)),
        )


@dataclass(slots=True)
class PendingRequest:
    qq: str
    flag: str
    comment: str
    received_at: float
    last_notified_at: float = 0.0
    last_failed_at: float = 0.0
    platform_id: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PendingRequest | None:
        qq = normalize_qq(raw.get("qq"))
        flag = str(raw.get("flag") or "").strip()
        if not qq or not flag:
            return None
        received_at = _parse_finite_float(raw.get("received_at"), 0.0)
        last_notified_at = _parse_finite_float(raw.get("last_notified_at"), 0.0)
        last_failed_at = _parse_finite_float(raw.get("last_failed_at"), 0.0)
        if received_at is None or last_notified_at is None or last_failed_at is None:
            return None
        return cls(
            qq=qq,
            flag=flag,
            comment=clean_single_line(raw.get("comment", ""), MAX_COMMENT_LEN),
            received_at=received_at,
            last_notified_at=last_notified_at,
            last_failed_at=last_failed_at,
            platform_id=clean_single_line(raw.get("platform_id", ""), 64),
        )


@dataclass(slots=True)
class ProcessedFlag:
    qq: str
    flag: str
    processed_at: float
    platform_id: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ProcessedFlag | None:
        qq = normalize_qq(raw.get("qq"))
        flag = str(raw.get("flag") or "").strip()
        if not qq or not flag:
            return None
        processed_at = _parse_finite_float(raw.get("processed_at"), 0.0)
        if processed_at is None or processed_at <= 0:
            return None
        return cls(
            qq=qq,
            flag=flag,
            processed_at=processed_at,
            platform_id=clean_single_line(raw.get("platform_id", ""), 64),
        )


@dataclass(slots=True)
class CollidedFlag:
    flag: str
    detected_at: float
    platform_id: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CollidedFlag | None:
        flag = str(raw.get("flag") or "").strip()
        if not flag:
            return None
        detected_at = _parse_finite_float(raw.get("detected_at"), 0.0)
        if detected_at is None or detected_at <= 0:
            return None
        return cls(
            flag=flag,
            detected_at=detected_at,
            platform_id=clean_single_line(raw.get("platform_id", ""), 64),
        )


@dataclass(slots=True)
class WhitelistState:
    whitelist: dict[tuple[str, str], WhitelistEntry]
    pending: dict[tuple[str, str], PendingRequest]
    processed: dict[tuple[str, str, str], ProcessedFlag]
    collided: dict[tuple[str, str], CollidedFlag]


CommandAction = Literal["help", "add", "list", "del", "clear", "pending", "scan", "error"]


@dataclass(slots=True, frozen=True)
class ParsedCommand:
    action: CommandAction
    qq: str = ""
    remark: str = ""
    error: str = ""


def normalize_qq(value: object) -> str | None:
    """Return canonical QQ string (5-12 ASCII digits, no leading zero) or None."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if QQ_RE.fullmatch(text):
        return text
    return None


def clean_single_line(value: object, max_len: int) -> str:
    """Collapse control chars/newlines into single spaces and bound length."""
    if value is None:
        return ""
    text = _CONTROL_RE.sub(" ", str(value))
    text = _MULTI_SPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def normalize_remark(raw: str) -> tuple[str, str | None]:
    """Validate and clean an admin-supplied friend remark."""
    cleaned = _CONTROL_RE.sub(" ", raw or "")
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > MAX_REMARK_LEN:
        return "", f"备注长度不能超过 {MAX_REMARK_LEN} 个字符。"
    return cleaned, None


def format_cst(ts: float) -> str:
    """Format a Unix timestamp (seconds or milliseconds) in Asia/Shanghai."""
    if not math.isfinite(ts) or ts <= 0:
        return "未知时间"
    if ts > 10**12:
        ts = ts / 1000.0
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(CST)
    except (OSError, OverflowError, ValueError):
        return "未知时间"
    return dt.strftime("%Y-%m-%d %H:%M")


def format_remaining(seconds: float) -> str:
    """Format a positive remaining duration concisely in Chinese."""
    total_minutes = max(1, int((seconds + 59) // 60))
    hours, minutes = divmod(total_minutes, 60)
    if hours >= 24:
        days, rem_hours = divmod(hours, 24)
        return f"{days}天{rem_hours}小时" if rem_hours else f"{days}天"
    if hours > 0:
        return f"{hours}小时{minutes}分" if minutes else f"{hours}小时"
    return f"{minutes}分钟"


def _strip_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "<redacted-url>"
    netloc = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else parts.netloc
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def format_error_brief(exc: BaseException) -> str:
    """Return a concise, sanitized single-line error description."""
    raw = str(exc)
    redacted = _URL_RE.sub(_strip_url, raw)
    redacted = _BEARER_RE.sub(r"\1<redacted>", redacted)
    redacted = _SECRET_DICT_RE.sub(r"\1<redacted>", redacted)
    redacted = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=<redacted>", redacted)
    detail = clean_single_line(redacted, MAX_ERROR_LEN)
    name = type(exc).__name__
    return f"{name}: {detail}" if detail else name


def _classify_user_error(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "请求超时"
    if _is_no_such_request(exc):
        return "申请已失效或不存在"
    return f"接口异常（{type(exc).__name__}）"


def _is_no_such_request(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "no such request" in text or "不存在该请求" in text or "request not found" in text


def _is_not_friend_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "不是好友" in text or "not friend" in text or "not buddy" in text


def parse_command(raw_args: str) -> ParsedCommand:
    """Parse ``/friend-whitelist`` arguments into a structured command."""
    text = (raw_args or "").strip()
    if not text:
        return ParsedCommand(action="help")

    parts = text.split(None, 1)
    head = parts[0].strip()
    head_lower = head.lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if head_lower in {"help", "-h", "--help", "帮助"}:
        return ParsedCommand(action="help")
    if head_lower in {"list", "ls", "列表"}:
        if rest:
            return ParsedCommand(action="error", error="list 指令不接受额外参数。")
        return ParsedCommand(action="list")
    if head_lower in {"pending", "req", "requests", "待处理"}:
        if rest:
            return ParsedCommand(action="error", error="pending 指令不接受额外参数。")
        return ParsedCommand(action="pending")
    if head_lower in {"scan", "sync", "扫描"}:
        if rest:
            return ParsedCommand(action="error", error="scan 指令不接受额外参数。")
        return ParsedCommand(action="scan")
    if head_lower in {"clear", "清空"}:
        if rest:
            return ParsedCommand(action="error", error="clear 指令不接受额外参数。")
        return ParsedCommand(action="clear")
    if head_lower in {"del", "delete", "rm", "remove", "删除", "移除"}:
        if not rest:
            return ParsedCommand(action="error", error="请提供要移除的 QQ 号。")
        del_parts = rest.split()
        if len(del_parts) != 1:
            return ParsedCommand(action="error", error="del 指令一次仅接受一个 QQ 号。")
        qq = normalize_qq(del_parts[0])
        if not qq:
            return ParsedCommand(
                action="error", error="QQ 号格式无效（需为 5–12 位数字且不能以 0 开头）。"
            )
        return ParsedCommand(action="del", qq=qq)
    if head_lower in {"add", "添加"}:
        if not rest:
            return ParsedCommand(action="error", error="请提供要添加的 QQ 号。")
        add_parts = rest.split(None, 1)
        qq = normalize_qq(add_parts[0])
        if not qq:
            return ParsedCommand(
                action="error", error="QQ 号格式无效（需为 5–12 位数字且不能以 0 开头）。"
            )
        remark_raw = add_parts[1] if len(add_parts) > 1 else ""
        remark, err = normalize_remark(remark_raw)
        if err:
            return ParsedCommand(action="error", error=err)
        return ParsedCommand(action="add", qq=qq, remark=remark)

    qq = normalize_qq(head)
    if qq:
        remark, err = normalize_remark(rest)
        if err:
            return ParsedCommand(action="error", error=err)
        return ParsedCommand(action="add", qq=qq, remark=remark)

    if head.isdigit():
        return ParsedCommand(
            action="error", error="QQ 号格式无效（需为 5–12 位 ASCII 数字且不能以 0 开头）。"
        )
    return ParsedCommand(action="error", error=f"未知子命令：{clean_single_line(head, 32)}")


def _extract_doubt_qq(item: Mapping[str, Any]) -> str | None:
    """Extract QQ number from NapCat's ``get_doubt_friends_add_request`` record."""
    return normalize_qq(item.get("uin")) or normalize_qq(item.get("user_id"))


def _extract_doubt_time(item: Mapping[str, Any]) -> float:
    parsed = _parse_finite_float(item.get("time"), 0.0)
    return parsed if parsed is not None else 0.0


class FriendWhitelistStore:
    """Atomic, 0600-protected JSON persistence for whitelist and pending requests."""

    def __init__(self, path: Path, *, warn: LogCallback | None = None) -> None:
        self.path = path
        self._warn = warn or (lambda _msg: None)
        self.state = self._load()

    def _quarantine_corrupt_file(self) -> None:
        try:
            backup = self.path.with_name(
                f"{self.path.name}.corrupt.{int(time.time())}"
            )
            os.replace(self.path, backup)
            self._warn(f"[friend-whitelist] 已将损坏状态文件备份为 {backup.name}")
        except OSError:
            pass

    def _load(self) -> WhitelistState:
        empty = WhitelistState(whitelist={}, pending={}, processed={}, collided={})
        if not self.path.exists():
            return empty
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._warn(
                f"[friend-whitelist] 读取状态文件失败，将使用空状态: {format_error_brief(exc)}"
            )
            self._quarantine_corrupt_file()
            return empty
        if not isinstance(raw, Mapping):
            self._warn("[friend-whitelist] 状态文件顶层非 JSON 对象，将使用空状态")
            self._quarantine_corrupt_file()
            return empty

        def _iter_items(section: Any) -> Iterable[Any]:
            if isinstance(section, Mapping):
                return section.values()
            if isinstance(section, list):
                return section
            return ()

        whitelist: dict[tuple[str, str], WhitelistEntry] = {}
        for item in _iter_items(raw.get("whitelist")):
            if isinstance(item, Mapping):
                entry = WhitelistEntry.from_dict(item)
                if entry is not None:
                    whitelist[(entry.platform_id, entry.qq)] = entry
        if len(whitelist) > MAX_WHITELIST:
            self._warn(
                f"[friend-whitelist] 状态文件白名单超出上限（{len(whitelist)}>{MAX_WHITELIST}），将保留最新条目"
            )
            newest = sorted(
                whitelist.values(),
                key=lambda item: (item.expires_at, item.created_at),
                reverse=True,
            )[:MAX_WHITELIST]
            whitelist = {(entry.platform_id, entry.qq): entry for entry in newest}

        pending: dict[tuple[str, str], PendingRequest] = {}
        for item in _iter_items(raw.get("pending")):
            if isinstance(item, Mapping):
                req = PendingRequest.from_dict(item)
                if req is not None:
                    pending[(req.platform_id, req.qq)] = req

        processed: dict[tuple[str, str, str], ProcessedFlag] = {}
        for item in _iter_items(raw.get("processed")):
            if isinstance(item, Mapping):
                rec = ProcessedFlag.from_dict(item)
                if rec is not None:
                    processed[(rec.platform_id, rec.qq, rec.flag)] = rec

        collided: dict[tuple[str, str], CollidedFlag] = {}
        for item in _iter_items(raw.get("collided")):
            if isinstance(item, Mapping):
                col = CollidedFlag.from_dict(item)
                if col is not None:
                    collided[(col.platform_id, col.flag)] = col

        return WhitelistState(
            whitelist=whitelist, pending=pending, processed=processed, collided=collided
        )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        payload = {
            "version": SCHEMA_VERSION,
            "whitelist": [
                asdict(entry)
                for entry in sorted(
                    self.state.whitelist.values(), key=lambda item: item.expires_at
                )
            ],
            "pending": [
                asdict(req)
                for req in sorted(
                    self.state.pending.values(),
                    key=lambda item: item.received_at,
                    reverse=True,
                )
            ],
            "processed": [
                asdict(rec)
                for rec in sorted(
                    self.state.processed.values(),
                    key=lambda item: item.processed_at,
                    reverse=True,
                )
            ],
            "collided": [
                asdict(col)
                for col in sorted(
                    self.state.collided.values(),
                    key=lambda item: item.detected_at,
                    reverse=True,
                )
            ],
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def prune(self, now: float) -> bool:
        """Drop expired entries and enforce bounded pending/processed caps."""
        changed = False
        for qq in [
            k for k, entry in self.state.whitelist.items() if entry.expires_at <= now
        ]:
            self.state.whitelist.pop(qq, None)
            changed = True

        for qq in [
            k
            for k, req in self.state.pending.items()
            if req.received_at + PENDING_TTL_SECONDS <= now
        ]:
            self.state.pending.pop(qq, None)
            changed = True

        if len(self.state.pending) > MAX_PENDING:
            oldest = sorted(
                self.state.pending.values(), key=lambda item: item.received_at
            )
            for req in oldest[: len(self.state.pending) - MAX_PENDING]:
                self.state.pending.pop((req.platform_id, req.qq), None)
                changed = True

        for key in [
            k
            for k, rec in self.state.processed.items()
            if rec.processed_at + PROCESSED_TTL_SECONDS <= now
        ]:
            self.state.processed.pop(key, None)
            changed = True

        if len(self.state.processed) > MAX_PROCESSED:
            oldest_proc = sorted(
                self.state.processed.values(), key=lambda item: item.processed_at
            )
            for rec in oldest_proc[: len(self.state.processed) - MAX_PROCESSED]:
                self.state.processed.pop((rec.platform_id, rec.qq, rec.flag), None)
                changed = True

        for key in [
            k
            for k, col in self.state.collided.items()
            if col.detected_at + PROCESSED_TTL_SECONDS <= now
        ]:
            self.state.collided.pop(key, None)
            changed = True

        if len(self.state.collided) > MAX_FLAG_OWNERS:
            oldest_col = sorted(
                self.state.collided.values(), key=lambda item: item.detected_at
            )
            for col in oldest_col[: len(self.state.collided) - MAX_FLAG_OWNERS]:
                self.state.collided.pop((col.platform_id, col.flag), None)
                changed = True

        return changed


@dataclass(slots=True)
class _AttemptResult:
    status: Literal["approved", "submitted", "not_found", "failed", "collision", "revoked"]
    source: Literal["normal", "doubt", ""] = ""
    remark_applied: bool | None = None
    error: str = ""
    stale_pending_flag: str = ""
    submitted_flag: str = ""
    doubt_error: str = ""
    doubt_checked: bool = False


class FriendWhitelistService:
    """Coordinates state, OneBot 11 approval calls, versioning, and rate limits."""

    def __init__(
        self,
        store: FriendWhitelistStore,
        *,
        clock: Callable[[], float] = time.time,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        notify_cooldown_seconds: float = NOTIFY_COOLDOWN_SECONDS,
        global_notify_limit: int = GLOBAL_NOTIFY_LIMIT,
        global_notify_window: float = GLOBAL_NOTIFY_WINDOW_SECONDS,
        rpc_timeout_seconds: float = RPC_TIMEOUT_SECONDS,
        confirm_retry_delays: tuple[float, ...] = (0.3, 1.0, 2.0),
        remark_retry_delays: tuple[float, ...] = (0.5, 1.5, 3.0),
        warn: LogCallback | None = None,
        info: LogCallback | None = None,
    ) -> None:
        self.store = store
        self._clock = clock
        self._ttl_seconds = ttl_seconds
        self._notify_cooldown_seconds = notify_cooldown_seconds
        self._global_notify_limit = global_notify_limit
        self._global_notify_window = global_notify_window
        self._rpc_timeout = rpc_timeout_seconds
        self._confirm_retry_delays = confirm_retry_delays
        self._remark_retry_delays = remark_retry_delays
        self._warn = warn or (lambda _msg: None)
        self._info = info or (lambda _msg: None)
        self._lock = asyncio.Lock()
        self._approving_keys: set[tuple[str, str]] = set()
        self._dirty = False
        max_ver = max(
            (e.version for e in store.state.whitelist.values()), default=0
        )
        self._version_seq = max_ver
        self._clear_epoch: dict[str, int] = {}
        self._key_epoch: dict[tuple[str, str], int] = {}
        self._flag_owners: OrderedDict[tuple[str, str], set[str]] = OrderedDict()
        for req in store.state.pending.values():
            self._record_flag_owner(req.platform_id, req.flag, req.qq, now=None)
        self._stranger_notify_ts: deque[float] = deque()
        self._suppressed_stranger_count = 0

    def _next_version(self) -> int:
        self._version_seq += 1
        return self._version_seq

    def _bump_key_epoch(self, key: tuple[str, str]) -> int:
        ver = self._next_version()
        self._key_epoch[key] = ver
        return ver

    def _bump_clear_epoch(self, platform_id: str) -> int:
        ver = self._next_version()
        self._clear_epoch[platform_id] = ver
        return ver

    def _current_key_epoch(self, key: tuple[str, str]) -> int:
        return max(self._clear_epoch.get(key[0], 0), self._key_epoch.get(key, 0))

    def _is_token_valid(self, key: tuple[str, str], token: int) -> bool:
        return self._current_key_epoch(key) == token

    def _record_flag_owner(
        self, platform_id: str, flag: str, qq: str, *, now: float | None
    ) -> bool:
        """Record ``(platform_id, flag) -> qq``; return True if a new collision was persisted."""
        fkey = (platform_id, flag)
        owners = self._flag_owners.get(fkey)
        if owners is None:
            owners = set()
            self._flag_owners[fkey] = owners
        else:
            self._flag_owners.move_to_end(fkey)
        owners.add(qq)
        while len(self._flag_owners) > MAX_FLAG_OWNERS:
            self._flag_owners.popitem(last=False)
        if len(owners) >= 2 and now is not None:
            self.store.state.collided[fkey] = CollidedFlag(
                flag=flag, detected_at=now, platform_id=platform_id
            )
            return True
        return False

    def _has_flag_collision(self, platform_id: str, flag: str, qq: str) -> bool:
        fkey = (platform_id, flag)
        if fkey in self.store.state.collided:
            return True
        owners = self._flag_owners.get(fkey)
        return bool(owners and (owners - {qq}))

    def _safe_save(self) -> bool:
        try:
            self.store.save()
            self._dirty = False
            return True
        except OSError as exc:
            self._dirty = True
            self._warn(f"[friend-whitelist] 保存状态文件失败: {format_error_brief(exc)}")
            return False

    def _take_stranger_notify_slot(self, now: float) -> tuple[bool, int, bool]:
        """Return (allowed, prior_suppressed, hit_limit_now)."""
        cutoff = now - self._global_notify_window
        while self._stranger_notify_ts and self._stranger_notify_ts[0] <= cutoff:
            self._stranger_notify_ts.popleft()
        if len(self._stranger_notify_ts) >= self._global_notify_limit:
            self._suppressed_stranger_count += 1
            return False, 0, False
        self._stranger_notify_ts.append(now)
        prior = self._suppressed_stranger_count
        self._suppressed_stranger_count = 0
        hit_limit_now = len(self._stranger_notify_ts) >= self._global_notify_limit
        return True, prior, hit_limit_now

    async def _call(self, bot: OneBotClient, action: str, **params: Any) -> Any:
        return await asyncio.wait_for(
            bot.call_action(action, **params), timeout=self._rpc_timeout
        )

    async def _fetch_friend_ids(
        self, bot: OneBotClient, *, no_cache: bool = False
    ) -> set[str] | None:
        try:
            params = {"no_cache": True} if no_cache else {}
            rows = await self._call(bot, "get_friend_list", **params)
        except Exception as exc:
            self._warn(f"[friend-whitelist] 获取好友列表失败: {format_error_brief(exc)}")
            return None
        if not isinstance(rows, list):
            self._warn("[friend-whitelist] get_friend_list 返回格式非列表")
            return None
        ids: set[str] = set()
        for row in rows:
            if isinstance(row, Mapping):
                qq = normalize_qq(row.get("user_id")) or normalize_qq(row.get("uin"))
                if qq:
                    ids.add(qq)
        return ids

    async def _confirm_is_friend(self, bot: OneBotClient, qq: str) -> bool:
        delays = self._confirm_retry_delays or (0.0,)
        for delay in delays:
            if delay > 0:
                await asyncio.sleep(delay)
            friend_ids = await self._fetch_friend_ids(bot, no_cache=True)
            if friend_ids is not None and qq in friend_ids:
                return True
        return False

    async def _fetch_doubt_requests(
        self, bot: OneBotClient
    ) -> tuple[list[dict[str, Any]] | None, str]:
        try:
            rows = await self._call(
                bot, "get_doubt_friends_add_request", count=DOUBT_FETCH_COUNT
            )
        except Exception as exc:
            self._warn(
                f"[friend-whitelist] 获取过滤好友申请失败: {format_error_brief(exc)}"
            )
            return None, _classify_user_error(exc)
        if not isinstance(rows, list):
            self._warn("[friend-whitelist] get_doubt_friends_add_request 返回格式非列表")
            return None, "返回格式异常"
        return [dict(row) for row in rows if isinstance(row, Mapping)], ""

    async def _apply_remark_with_retry(
        self, bot: OneBotClient, qq: str, remark: str
    ) -> bool:
        delays = self._remark_retry_delays or (0.0,)
        last_err: BaseException | None = None
        for idx, delay in enumerate(delays):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                await self._call(
                    bot, "set_friend_remark", user_id=str(qq), remark=remark
                )
                return True
            except Exception as exc:
                last_err = exc
                if _is_not_friend_error(exc) and idx + 1 < len(delays):
                    continue
                break
        if last_err is not None:
            self._warn(
                f"[friend-whitelist] 设置 {qq} 备注失败: {format_error_brief(last_err)}"
            )
        return False

    async def _submit_and_confirm_normal(
        self,
        bot: OneBotClient,
        platform_id: str,
        qq: str,
        flag: str,
        remark: str,
        *,
        is_still_valid: Callable[[], bool] | None = None,
    ) -> _AttemptResult:
        """Submit ``set_friend_add_request`` (without remark) and confirm membership."""
        async with self._lock:
            if is_still_valid is not None and not is_still_valid():
                return _AttemptResult(status="revoked")
            if self._has_flag_collision(platform_id, flag, qq):
                return _AttemptResult(
                    status="collision",
                    source="normal",
                    error="申请 flag 与其他 QQ 冲突，已暂停自动通过以防误审批",
                )
        try:
            # NapCat does not await NTQQ approvalFriendRequest before calling
            # setBuddyRemark, so we omit remark here and apply it after confirming.
            await self._call(bot, "set_friend_add_request", flag=str(flag), approve=True)
        except Exception as exc:
            if _is_no_such_request(exc):
                return _AttemptResult(
                    status="not_found", source="normal", stale_pending_flag=flag
                )
            self._warn(f"[friend-whitelist] 通过 {qq} 普通申请失败: {format_error_brief(exc)}")
            # Uncertain failure (e.g. timeout): check if approval actually landed.
            if await self._confirm_is_friend(bot, qq):
                remark_ok = (
                    await self._apply_remark_with_retry(bot, qq, remark)
                    if remark
                    else None
                )
                return _AttemptResult(
                    status="approved",
                    source="normal",
                    remark_applied=remark_ok,
                    submitted_flag=flag,
                )
            return _AttemptResult(
                status="failed", source="normal", error=_classify_user_error(exc)
            )

        confirmed = await self._confirm_is_friend(bot, qq)
        if not confirmed:
            return _AttemptResult(
                status="submitted", source="normal", submitted_flag=flag
            )
        remark_ok = (
            await self._apply_remark_with_retry(bot, qq, remark) if remark else None
        )
        return _AttemptResult(
            status="approved",
            source="normal",
            remark_applied=remark_ok,
            submitted_flag=flag,
        )

    async def _attempt_existing_approval(
        self,
        bot: OneBotClient,
        platform_id: str,
        qq: str,
        remark: str,
        pending_req: PendingRequest | None,
        doubt_rows: list[dict[str, Any]] | None,
        *,
        fetch_doubt_if_none: bool,
        is_still_valid: Callable[[], bool],
    ) -> _AttemptResult:
        stale_flag = ""

        if pending_req is not None:
            if not is_still_valid():
                return _AttemptResult(status="revoked")
            res = await self._submit_and_confirm_normal(
                bot,
                platform_id,
                qq,
                pending_req.flag,
                remark,
                is_still_valid=is_still_valid,
            )
            if res.status in ("approved", "submitted", "failed", "collision", "revoked"):
                return res
            stale_flag = res.stale_pending_flag

        if not is_still_valid():
            return _AttemptResult(status="revoked", stale_pending_flag=stale_flag)

        doubt_error = ""
        doubt_checked = doubt_rows is not None
        if doubt_rows is None and fetch_doubt_if_none:
            doubt_rows, doubt_error = await self._fetch_doubt_requests(bot)
            doubt_checked = doubt_rows is not None

        if not is_still_valid():
            return _AttemptResult(
                status="revoked",
                stale_pending_flag=stale_flag,
                doubt_error=doubt_error,
                doubt_checked=doubt_checked,
            )

        matched_doubt: dict[str, Any] | None = None
        if doubt_rows:
            candidates = [row for row in doubt_rows if _extract_doubt_qq(row) == qq]
            if candidates:
                candidates.sort(key=_extract_doubt_time, reverse=True)
                matched_doubt = candidates[0]

        if matched_doubt is not None:
            flag = str(matched_doubt.get("flag") or "").strip()
            if flag:
                async with self._lock:
                    if (platform_id, qq, f"doubt:{flag}") in self.store.state.processed:
                        return _AttemptResult(
                            status="submitted",
                            source="doubt",
                            stale_pending_flag=stale_flag,
                            submitted_flag=flag,
                            doubt_checked=True,
                        )
                try:
                    await self._call(
                        bot,
                        "set_doubt_friends_add_request",
                        flag=flag,
                        approve=True,
                    )
                except Exception as exc:
                    self._warn(
                        f"[friend-whitelist] 通过 {qq} 过滤申请失败: {format_error_brief(exc)}"
                    )
                    if await self._confirm_is_friend(bot, qq):
                        remark_ok = (
                            await self._apply_remark_with_retry(bot, qq, remark)
                            if remark
                            else None
                        )
                        return _AttemptResult(
                            status="approved",
                            source="doubt",
                            remark_applied=remark_ok,
                            stale_pending_flag=stale_flag,
                            doubt_checked=True,
                        )
                    return _AttemptResult(
                        status="failed",
                        source="doubt",
                        error=_classify_user_error(exc),
                        stale_pending_flag=stale_flag,
                        doubt_checked=True,
                    )
                confirmed = await self._confirm_is_friend(bot, qq)
                if not confirmed:
                    return _AttemptResult(
                        status="submitted",
                        source="doubt",
                        stale_pending_flag=stale_flag,
                        submitted_flag=flag,
                        doubt_checked=True,
                    )
                remark_ok = (
                    await self._apply_remark_with_retry(bot, qq, remark)
                    if remark
                    else None
                )
                return _AttemptResult(
                    status="approved",
                    source="doubt",
                    remark_applied=remark_ok,
                    stale_pending_flag=stale_flag,
                    submitted_flag=flag,
                    doubt_checked=True,
                )

        return _AttemptResult(
            status="not_found",
            stale_pending_flag=stale_flag,
            doubt_error=doubt_error,
            doubt_checked=doubt_checked,
        )

    def _begin_approving(self, key: tuple[str, str]) -> bool:
        if key in self._approving_keys:
            return False
        self._approving_keys.add(key)
        return True

    def _finish_approving(self, key: tuple[str, str]) -> None:
        self._approving_keys.discard(key)

    @staticmethod
    def _format_remark_suffix(remark: str, remark_applied: bool | None) -> str:
        if not remark:
            return ""
        if remark_applied is False:
            return f"（备注“{remark}”暂未写入，可稍后在 QQ 手动设置）"
        return f"（备注：{remark}）"

    @staticmethod
    def _proc_token(source: str, flag: str) -> str:
        return f"{source}:{flag}" if source == "doubt" else flag

    def _is_processed(self, platform_id: str, qq: str, source: str, flag: str) -> bool:
        return bool(flag) and (
            (platform_id, qq, self._proc_token(source, flag))
            in self.store.state.processed
        )

    def _mark_processed(
        self, platform_id: str, qq: str, source: str, flag: str, now: float
    ) -> None:
        if flag:
            tok = self._proc_token(source, flag)
            self.store.state.processed[(platform_id, qq, tok)] = ProcessedFlag(
                qq=qq, flag=tok, processed_at=now, platform_id=platform_id
            )

    def _pop_pending_if_flag(self, key: tuple[str, str], flag: str) -> bool:
        if not flag:
            return False
        cur = self.store.state.pending.get(key)
        if cur is not None and cur.flag == flag:
            self.store.state.pending.pop(key, None)
            return True
        return False

    def _consume_approved(
        self,
        platform_id: str,
        qq: str,
        source: str,
        submitted_flag: str,
        now: float,
    ) -> bool:
        key = (platform_id, qq)
        self.store.state.whitelist.pop(key, None)
        self.store.state.pending.pop(key, None)
        self._mark_processed(platform_id, qq, source, submitted_flag, now)
        self.store.prune(now)
        return self._safe_save()

    async def handle_command(
        self,
        raw_args: str,
        *,
        bot: OneBotClient | None,
        admin_id: str,
        admin_umo: str,
        platform_id: str = "",
        self_id: str = "",
        is_qq_sender: bool = False,
        bot_warning: str = "",
    ) -> str:
        parsed = parse_command(raw_args)
        if parsed.action == "help":
            return USAGE_TEXT
        if parsed.action == "error":
            return f"{parsed.error}\n\n{USAGE_TEXT}"
        if bot_warning:
            return bot_warning
        pid = clean_single_line(platform_id, 64)
        if parsed.action == "list":
            return await self._cmd_list(pid)
        if parsed.action == "del":
            return await self._cmd_del(pid, parsed.qq)
        if parsed.action == "clear":
            return await self._cmd_clear(pid)
        if parsed.action == "pending":
            return await self._cmd_pending(bot, pid)
        if parsed.action == "scan":
            return await self._cmd_scan(bot, pid)
        platform_id = pid
        return await self._cmd_add(
            parsed.qq,
            parsed.remark,
            bot=bot,
            admin_id=admin_id,
            admin_umo=admin_umo,
            platform_id=platform_id,
            self_id=self_id,
            is_qq_sender=is_qq_sender,
        )

    async def _cmd_add(
        self,
        qq: str,
        remark: str,
        *,
        bot: OneBotClient | None,
        admin_id: str,
        admin_umo: str,
        platform_id: str,
        self_id: str,
        is_qq_sender: bool,
    ) -> str:
        if self_id and qq == self_id:
            return "不能将机器人自己加入好友白名单。"
        if is_qq_sender and admin_id and qq == admin_id:
            return "不能将自己加入好友白名单。"

        key = (platform_id, qq)
        now = self._clock()
        async with self._lock:
            pruned = self.store.prune(now)
            existing_entry = self.store.state.whitelist.get(key)
            if existing_entry is None and len(self.store.state.whitelist) >= MAX_WHITELIST:
                if pruned:
                    self._safe_save()
                return (
                    f"好友预授权白名单已达上限（{MAX_WHITELIST} 条），"
                    "请先使用 /friend-whitelist del 或 clear 清理。"
                )
            effective_remark = remark or (existing_entry.remark if existing_entry else "")
            was_awaiting = existing_entry.awaiting_confirm if existing_entry else False
            if not self._begin_approving(key):
                if pruned:
                    self._safe_save()
                return f"{qq} 正在审批处理中，请稍后再试。"
            token = self._bump_key_epoch(key)
            pending_req = self.store.state.pending.get(key)
            if pruned:
                self._safe_save()

        def is_valid() -> bool:
            return self._is_token_valid(key, token)

        notes: list[str] = []
        awaiting_confirm = was_awaiting
        tried_flag = pending_req.flag if pending_req else ""
        try:
            if bot is not None:
                if not self_id:
                    try:
                        info = await self._call(bot, "get_login_info")
                        if isinstance(info, Mapping):
                            self_id = normalize_qq(info.get("user_id")) or ""
                    except Exception:
                        self_id = ""
                    if not is_valid():
                        return f"已取消对 {qq} 的添加：操作期间白名单已被移除、清空或刷新。"
                    if self_id and qq == self_id:
                        return "不能将机器人自己加入好友白名单。"

                friend_ids = await self._fetch_friend_ids(bot)
                if not is_valid():
                    return f"已取消对 {qq} 的添加：操作期间白名单已被移除、清空或刷新。"
                if friend_ids is not None and qq in friend_ids:
                    remark_ok: bool | None = None
                    if was_awaiting and effective_remark:
                        remark_ok = await self._apply_remark_with_retry(
                            bot, qq, effective_remark
                        )
                    async with self._lock:
                        removed = self.store.state.whitelist.pop(key, None) is not None
                        removed |= self.store.state.pending.pop(key, None) is not None
                        saved = self._safe_save() if (removed or self._dirty) else True
                    if was_awaiting:
                        suffix = self._format_remark_suffix(effective_remark, remark_ok)
                        msg = f"已确认 {qq} 成为好友{suffix}，并已从白名单移除。"
                    else:
                        msg = f"{qq} 已经是好友，无需加入白名单。"
                    if not saved:
                        msg += "\n注意：状态文件保存失败，请检查磁盘空间与权限。"
                    return msg

                attempt = await self._attempt_existing_approval(
                    bot,
                    platform_id,
                    qq,
                    effective_remark,
                    pending_req,
                    None,
                    fetch_doubt_if_none=True,
                    is_still_valid=is_valid,
                )
                if attempt.stale_pending_flag:
                    async with self._lock:
                        if self._pop_pending_if_flag(key, attempt.stale_pending_flag):
                            self._safe_save()
                if attempt.status == "revoked":
                    return f"已取消对 {qq} 的添加：操作期间白名单已被移除、清空或刷新。"
                if attempt.status == "approved":
                    async with self._lock:
                        saved = self._consume_approved(
                            platform_id, qq, attempt.source, attempt.submitted_flag, self._clock()
                        )
                    source_label = "过滤申请池" if attempt.source == "doubt" else "待审批队列"
                    suffix = self._format_remark_suffix(
                        effective_remark, attempt.remark_applied
                    )
                    self._info(f"[friend-whitelist] 管理员触发已通过 {qq}（来源：{source_label}）")
                    msg = f"已在{source_label}中找到并确认通过 {qq} 的好友申请{suffix}。"
                    if not saved:
                        msg += "\n注意：状态文件保存失败，重启后可能残留旧记录，请检查磁盘。"
                    return msg
                if attempt.status == "submitted":
                    awaiting_confirm = True
                    async with self._lock:
                        self._mark_processed(
                            platform_id, qq, attempt.source, attempt.submitted_flag, self._clock()
                        )
                        if attempt.source == "normal":
                            self._pop_pending_if_flag(key, attempt.submitted_flag)
                        self._safe_save()
                    notes.append(
                        f"注意：已提交 {qq} 的通过请求，但暂未在好友列表中确认（可能同步延迟或底层失败），可稍后执行 /friend-whitelist scan 复核。"
                    )
                elif attempt.status == "collision":
                    notes.append(
                        f"注意：检测到 {qq} 的申请 flag 与其他 QQ 冲突（存在误通过风险），已暂停自动通过，请在 QQ 客户端人工处理。"
                    )
                elif attempt.status == "failed" and attempt.error:
                    if attempt.source == "normal" and pending_req is not None:
                        fail_now = self._clock()
                        async with self._lock:
                            cur = self.store.state.pending.get(key)
                            if cur and cur.flag == pending_req.flag:
                                cur.last_failed_at = fail_now
                                self._safe_save()
                    notes.append(f"注意：发现已有申请但本次通过失败（{attempt.error}）。")
                if attempt.doubt_error:
                    notes.append(f"注意：扫描 QQ 过滤池失败（{attempt.doubt_error}）。")

                while is_valid():
                    async with self._lock:
                        fresh = self.store.state.pending.get(key)
                        already = (
                            fresh is not None
                            and self._is_processed(platform_id, qq, "normal", fresh.flag)
                        )
                    if fresh is None or fresh.flag == tried_flag or already:
                        break
                    tried_flag = fresh.flag
                    retry_res = await self._submit_and_confirm_normal(
                        bot, platform_id, qq, fresh.flag, effective_remark, is_still_valid=is_valid
                    )
                    if retry_res.status == "revoked":
                        return f"已取消对 {qq} 的添加：操作期间白名单已被移除、清空或刷新。"
                    if retry_res.stale_pending_flag:
                        async with self._lock:
                            if self._pop_pending_if_flag(key, retry_res.stale_pending_flag):
                                self._safe_save()
                        continue
                    if retry_res.status == "approved":
                        async with self._lock:
                            saved = self._consume_approved(
                                platform_id, qq, "normal", retry_res.submitted_flag, self._clock()
                            )
                        suffix = self._format_remark_suffix(
                            effective_remark, retry_res.remark_applied
                        )
                        msg = f"已在待审批队列中找到并确认通过 {qq} 的好友申请{suffix}。"
                        if not saved:
                            msg += "\n注意：状态文件保存失败，重启后可能残留旧记录。"
                        return msg
                    if retry_res.status == "submitted":
                        awaiting_confirm = True
                        async with self._lock:
                            self._mark_processed(
                                platform_id, qq, "normal", retry_res.submitted_flag, self._clock()
                            )
                            self._pop_pending_if_flag(key, retry_res.submitted_flag)
                            self._safe_save()
                        notes.append(
                            f"注意：已提交 {qq} 的新申请通过请求，但暂未在好友列表中确认，可稍后 scan 复核。"
                        )
                        break
                    if retry_res.status == "collision":
                        notes.append(
                            f"注意：检测到 {qq} 的新申请 flag 与其他 QQ 冲突，已暂停自动通过。"
                        )
                        break
                    if retry_res.status == "failed" and retry_res.error:
                        fail_now = self._clock()
                        async with self._lock:
                            cur = self.store.state.pending.get(key)
                            if cur and cur.flag == fresh.flag:
                                cur.last_failed_at = fail_now
                                self._safe_save()
                        notes.append(f"注意：发现新申请但本次通过失败（{retry_res.error}）。")
                        break
            else:
                notes.append("注意：当前未找到在线 QQ 适配器，暂未扫描待审批/过滤池。")

            now = self._clock()
            entry = WhitelistEntry(
                qq=qq,
                remark=effective_remark,
                added_by_id=clean_single_line(admin_id, 64),
                added_by_umo=clean_single_line(admin_umo, 160),
                created_at=now,
                expires_at=now + self._ttl_seconds,
                platform_id=platform_id,
                version=token,
                awaiting_confirm=awaiting_confirm,
            )
            async with self._lock:
                if not is_valid():
                    return f"已取消对 {qq} 的添加：操作期间白名单已被移除、清空或刷新。"
                self.store.prune(now)
                prev = self.store.state.whitelist.get(key)
                if prev is None and len(self.store.state.whitelist) >= MAX_WHITELIST:
                    return (
                        f"好友预授权白名单已达上限（{MAX_WHITELIST} 条），"
                        "请先清理后再试。"
                    )
                self.store.state.whitelist[key] = entry
                if not self._safe_save():
                    if prev is None:
                        self.store.state.whitelist.pop(key, None)
                    else:
                        self.store.state.whitelist[key] = prev
                    return f"写入状态文件失败，{qq} 未加入好友预授权白名单，请检查磁盘空间与权限。"
        finally:
            self._finish_approving(key)

        verb = "已刷新" if existing_entry is not None else "已将"
        remark_part = f"备注：{effective_remark}，" if effective_remark else ""
        expire_str = format_cst(entry.expires_at)
        self_hint = f"（{self_id}）" if self_id else ""
        notify_target = "你" if is_qq_sender else "已配置的 QQ 管理员"
        lines = [
            f"{verb} {qq} 写入好友预授权白名单（{remark_part}有效期至 {expire_str} CST）。",
            f"QQ 不支持机器人主动加人，请让对方主动搜索机器人 QQ{self_hint}、扫码或通过共同群发起申请，收到后会自动通过并私聊通知{notify_target}。",
            "若对方申请后未自动通过（可能被 QQ 折叠进过滤池，NapCat 不会主动推送该事件），请执行 /friend-whitelist scan 补扫。",
        ]
        lines.extend(notes)
        return "\n".join(lines)

    async def _cmd_list(self, platform_id: str) -> str:
        now = self._clock()
        async with self._lock:
            if self.store.prune(now) or self._dirty:
                self._safe_save()
            entries = sorted(
                (
                    e
                    for (pid, _qq), e in self.store.state.whitelist.items()
                    if pid == platform_id
                ),
                key=lambda item: item.expires_at,
            )
            pending_count = sum(
                1 for (pid, _qq) in self.store.state.pending if pid == platform_id
            )

        if not entries:
            msg = "当前没有有效的好友预授权白名单条目。"
            if pending_count:
                msg += f"\n另有 {pending_count} 条已缓存的普通待处理申请，可用 /friend-whitelist pending 查看。"
            return msg

        lines = [f"当前有效好友预授权白名单（共 {len(entries)} 条）："]
        for entry in entries:
            remark_part = f" · 备注：{entry.remark}" if entry.remark else ""
            status_part = " · 待确认好友" if entry.awaiting_confirm else ""
            rem = format_remaining(entry.expires_at - now)
            lines.append(
                f"• {entry.qq}{remark_part}{status_part} · 剩余 {rem}（至 {format_cst(entry.expires_at)}）"
            )
        if pending_count:
            lines.append(
                f"另缓存有 {pending_count} 条普通待处理申请，可用 /friend-whitelist pending 查看。"
            )
        return "\n".join(lines)

    async def _cmd_del(self, platform_id: str, qq: str) -> str:
        key = (platform_id, qq)
        now = self._clock()
        async with self._lock:
            pruned = self.store.prune(now)
            was_inflight = key in self._approving_keys
            self._bump_key_epoch(key)
            removed = self.store.state.whitelist.pop(key, None) is not None
            was_dirty = self._dirty
            saved = self._safe_save() if (removed or pruned or was_dirty) else True

        if removed or was_inflight:
            msg = (
                f"已从好友预授权白名单移除 {qq}。"
                if removed
                else f"已撤销 {qq} 正在进行中的白名单操作。"
            )
            if was_inflight:
                msg += "\n注意：该 QQ 有一笔审批任务正在执行，已阻止后续重试与回写，但已发出的 RPC 可能仍会生效。"
            if not saved:
                msg += "\n警告：已在内存中移除，但写入状态文件失败（重启后旧授权可能恢复），请立即检查磁盘空间与权限。"
            return msg
        if was_dirty:
            if saved:
                return f"{qq} 不在当前白名单中，且已补写完成此前失败的状态保存。"
            return f"{qq} 不在当前白名单中，但补写状态文件仍失败，请检查磁盘空间与权限。"
        return f"{qq} 不在当前好友预授权白名单中。"

    async def _cmd_clear(self, platform_id: str) -> str:
        now = self._clock()
        async with self._lock:
            pruned = self.store.prune(now)
            inflight_count = sum(1 for (pid, _qq) in self._approving_keys if pid == platform_id)
            self._bump_clear_epoch(platform_id)
            targets = [k for k in self.store.state.whitelist if k[0] == platform_id]
            for k in targets:
                self.store.state.whitelist.pop(k, None)
            count = len(targets)
            was_dirty = self._dirty
            saved = self._safe_save() if (count or pruned or was_dirty) else True

        if not count and not inflight_count:
            if was_dirty:
                if saved:
                    return "好友预授权白名单本就是空的，已补写完成此前失败的状态保存。"
                return "好友预授权白名单在内存中为空，但写入状态文件仍失败，请检查磁盘空间与权限。"
            return "好友预授权白名单本就是空的。"
        msg = f"已清空好友预授权白名单（共移除 {count} 条）。"
        if inflight_count:
            msg += f"\n注意：当前有 {inflight_count} 笔审批任务正在执行，已阻止后续重试与回写，但已发出的 RPC 可能仍会生效。"
        if not saved:
            msg += "\n警告：已在内存中清空，但写入状态文件失败（重启后旧授权可能恢复），请立即检查磁盘空间与权限。"
        return msg

    async def _cmd_pending(self, bot: OneBotClient | None, platform_id: str) -> str:
        now = self._clock()
        async with self._lock:
            if self.store.prune(now) or self._dirty:
                self._safe_save()
            pending_list = sorted(
                (
                    req
                    for (pid, _qq), req in self.store.state.pending.items()
                    if pid == platform_id
                ),
                key=lambda item: item.received_at,
                reverse=True,
            )

        lines = ["【普通待处理申请缓存】"]
        if pending_list:
            for req in pending_list[:20]:
                comment = req.comment or "无"
                lines.append(
                    f"• {req.qq} · 时间：{format_cst(req.received_at)} · 验证：{comment}"
                )
            if len(pending_list) > 20:
                lines.append(f"…其余 {len(pending_list) - 20} 条已省略")
        else:
            lines.append("• 暂无（NapCat 仅实时推送上线后收到的普通申请，不支持回拉历史普通列表）")

        lines.append("")
        lines.append("【QQ 过滤/可疑申请池】")
        if bot is None:
            lines.append("• 当前未找到在线 QQ 适配器，无法查询。")
        else:
            doubt_rows, doubt_err = await self._fetch_doubt_requests(bot)
            if doubt_rows is None:
                lines.append(f"• 查询失败：{doubt_err}")
            elif not doubt_rows:
                lines.append("• 暂无")
            else:
                doubt_rows.sort(key=_extract_doubt_time, reverse=True)
                for row in doubt_rows[:20]:
                    qq = _extract_doubt_qq(row) or "未知QQ"
                    nick = clean_single_line(
                        row.get("nick") or row.get("nickname") or "", 40
                    )
                    msg = clean_single_line(row.get("msg") or "", 80)
                    reason = clean_single_line(row.get("reason") or "", 60)
                    ts = format_cst(_extract_doubt_time(row))
                    parts = [f"• {qq}"]
                    if nick:
                        parts.append(f"({nick})")
                    parts.append(f"· {ts}")
                    if msg:
                        parts.append(f"· 验证：{msg}")
                    if reason:
                        parts.append(f"· 原因：{reason}")
                    lines.append(" ".join(parts))
                if len(doubt_rows) > 20:
                    lines.append(f"…其余 {len(doubt_rows) - 20} 条已省略")

        lines.append("")
        lines.append("如需通过其中某位，发送：/friend-whitelist <QQ号> [备注]")
        return "\n".join(lines)

    async def _cmd_scan(self, bot: OneBotClient | None, platform_id: str) -> str:
        if bot is None:
            return "当前未找到在线 QQ 适配器，无法扫描待审批/过滤池。"

        now = self._clock()
        async with self._lock:
            if self.store.prune(now):
                self._safe_save()
            qq_list = [
                e.qq
                for e in sorted(
                    (
                        item
                        for (pid, _qq), item in self.store.state.whitelist.items()
                        if pid == platform_id
                    ),
                    key=lambda item: item.expires_at,
                )
            ]

        if not qq_list:
            return "当前没有有效的好友预授权白名单条目，无需扫描。"

        friend_ids = await self._fetch_friend_ids(bot, no_cache=True)
        doubt_rows, doubt_err = await self._fetch_doubt_requests(bot)

        approved: list[str] = []
        submitted: list[str] = []
        already_friends: list[str] = []
        failed: list[str] = []
        skipped_busy: list[str] = []
        waiting = 0
        unknown = 0
        save_failed = False

        for qq in qq_list:
            key = (platform_id, qq)
            now = self._clock()
            async with self._lock:
                if self.store.prune(now):
                    save_failed |= not self._safe_save()
                cur_entry = self.store.state.whitelist.get(key)
                if cur_entry is None or cur_entry.expires_at <= now:
                    continue
                if not self._begin_approving(key):
                    skipped_busy.append(qq)
                    continue
                expected_version = cur_entry.version
                expected_remark = cur_entry.remark
                was_awaiting = cur_entry.awaiting_confirm
                token = self._current_key_epoch(key)
                pending_req = self.store.state.pending.get(key)

            def entry_still_valid(
                _key: tuple[str, str] = key, _ver: int = expected_version, _tok: int = token
            ) -> bool:
                if not self._is_token_valid(_key, _tok):
                    return False
                e = self.store.state.whitelist.get(_key)
                return e is not None and e.version == _ver and e.expires_at > self._clock()

            try:
                if friend_ids is not None and qq in friend_ids:
                    remark_ok: bool | None = None
                    if was_awaiting and expected_remark:
                        remark_ok = await self._apply_remark_with_retry(
                            bot, qq, expected_remark
                        )
                    async with self._lock:
                        save_failed |= not self._consume_approved(
                            platform_id, qq, "", "", self._clock()
                        )
                    if was_awaiting:
                        suffix = self._format_remark_suffix(expected_remark, remark_ok)
                        approved.append(f"{qq}（延迟确认）{suffix}")
                    else:
                        already_friends.append(qq)
                    continue

                attempt = await self._attempt_existing_approval(
                    bot,
                    platform_id,
                    qq,
                    expected_remark,
                    pending_req,
                    doubt_rows,
                    fetch_doubt_if_none=False,
                    is_still_valid=entry_still_valid,
                )
                if attempt.stale_pending_flag:
                    async with self._lock:
                        if self._pop_pending_if_flag(key, attempt.stale_pending_flag):
                            save_failed |= not self._safe_save()
                if attempt.status == "revoked":
                    continue
                if attempt.status == "approved":
                    async with self._lock:
                        save_failed |= not self._consume_approved(
                            platform_id, qq, attempt.source, attempt.submitted_flag, self._clock()
                        )
                    label = "过滤池" if attempt.source == "doubt" else "普通队列"
                    suffix = self._format_remark_suffix(
                        expected_remark, attempt.remark_applied
                    )
                    approved.append(f"{qq}（{label}）{suffix}")
                elif attempt.status == "submitted":
                    async with self._lock:
                        self._mark_processed(
                            platform_id, qq, attempt.source, attempt.submitted_flag, self._clock()
                        )
                        if attempt.source == "normal":
                            self._pop_pending_if_flag(key, attempt.submitted_flag)
                        e = self.store.state.whitelist.get(key)
                        if e is not None and e.version == expected_version:
                            e.awaiting_confirm = True
                        save_failed |= not self._safe_save()
                    submitted.append(qq)
                elif attempt.status in ("failed", "collision"):
                    if attempt.status == "failed" and attempt.source == "normal" and pending_req is not None:
                        fail_now = self._clock()
                        async with self._lock:
                            cur = self.store.state.pending.get(key)
                            if cur and cur.flag == pending_req.flag:
                                cur.last_failed_at = fail_now
                                save_failed |= not self._safe_save()
                    failed.append(f"{qq}：{attempt.error}")
                elif was_awaiting:
                    submitted.append(qq)
                elif not attempt.doubt_checked:
                    unknown += 1
                else:
                    waiting += 1
            finally:
                self._finish_approving(key)

        lines = [
            f"白名单扫描完成：确认通过 {len(approved)}，已提交待确认 {len(submitted)}，"
            f"已是好友 {len(already_friends)}，待对方申请 {waiting}，未能确认 {unknown}，失败 {len(failed)}。"
        ]
        if approved:
            lines.append("已通过：" + "；".join(approved))
        if submitted:
            lines.append("已提交待确认：" + "、".join(submitted))
        if already_friends:
            lines.append("已是好友（已清理）：" + "、".join(already_friends))
        if failed:
            lines.append("失败：" + "；".join(failed))
        if skipped_busy:
            lines.append("正在审批跳过：" + "、".join(skipped_busy))
        if doubt_err:
            lines.append(f"注意：查询 QQ 过滤池失败（{doubt_err}），未确认条目请稍后重试。")
        if save_failed:
            lines.append("警告：部分状态保存失败，请检查磁盘空间与权限。")
        return "\n".join(lines)

    async def handle_friend_request(
        self,
        *,
        bot: OneBotClient,
        qq_raw: object,
        flag_raw: object,
        comment_raw: object,
        platform_id: str,
        notify: NotifyCallback,
    ) -> None:
        qq = normalize_qq(qq_raw)
        flag = str(flag_raw or "").strip()
        if not qq or not flag:
            self._warn("[friend-whitelist] 收到字段不完整的 friend request 事件，已忽略")
            return
        pid = clean_single_line(platform_id, 64)
        key = (pid, qq)
        comment = clean_single_line(comment_raw, MAX_COMMENT_LEN)
        now = self._clock()

        should_notify_pending = False
        prior_suppressed = 0
        hit_limit_now = False
        entry: WhitelistEntry | None = None
        token = 0
        expected_version = 0

        async with self._lock:
            self.store.prune(now)
            if self._record_flag_owner(pid, flag, qq, now=now):
                self._safe_save()
            if self._is_processed(pid, qq, "normal", flag):
                return

            prev = self.store.state.pending.get(key)
            is_new_flag = prev is None or prev.flag != flag
            entry = self.store.state.whitelist.get(key)

            if entry is None:
                in_flight = key in self._approving_keys
                last_notified = prev.last_notified_at if prev else 0.0
                cooldown_ok = (
                    prev is None
                    or (now - prev.last_notified_at) >= self._notify_cooldown_seconds
                )
                if not in_flight and is_new_flag and cooldown_ok:
                    allowed, prior_suppressed, hit_limit_now = (
                        self._take_stranger_notify_slot(now)
                    )
                    if allowed:
                        should_notify_pending = True
                        last_notified = now
                self.store.state.pending[key] = PendingRequest(
                    qq=qq,
                    flag=flag,
                    comment=comment,
                    received_at=now,
                    last_notified_at=last_notified,
                    last_failed_at=prev.last_failed_at if (prev and not is_new_flag) else 0.0,
                    platform_id=pid,
                )
                self.store.prune(now)
                self._safe_save()
            else:
                if (
                    prev is not None
                    and not is_new_flag
                    and prev.last_failed_at > 0
                    and (now - prev.last_failed_at) < self._notify_cooldown_seconds
                ):
                    return
                self.store.state.pending[key] = PendingRequest(
                    qq=qq,
                    flag=flag,
                    comment=comment,
                    received_at=now,
                    last_notified_at=prev.last_notified_at if prev else 0.0,
                    last_failed_at=prev.last_failed_at if (prev and not is_new_flag) else 0.0,
                    platform_id=pid,
                )
                self.store.prune(now)
                self._safe_save()
                if not self._begin_approving(key):
                    self._info(f"[friend-whitelist] {qq} 正在审批中，已缓存新 flag 待后续处理")
                    return
                token = self._current_key_epoch(key)
                expected_version = entry.version

        if entry is None:
            if should_notify_pending:
                lines = [
                    f"收到 {qq} 的好友申请（未在白名单）。",
                    f"验证消息：{comment or '无'}",
                    f"如需通过请私聊：/friend-whitelist {qq} [备注]",
                ]
                if prior_suppressed:
                    lines.append(
                        f"（此前有 {prior_suppressed} 条陌生人申请已静默缓存，可用 /friend-whitelist pending 查看。）"
                    )
                if hit_limit_now:
                    lines.append("（陌生人通知已达频率上限，短时间内的新申请将静默缓存。）")
                await self._safe_notify(notify, None, pid, "\n".join(lines))
            return

        current_flag = flag
        current_comment = comment
        current_entry = entry

        def req_still_valid() -> bool:
            if not self._is_token_valid(key, token):
                return False
            e = self.store.state.whitelist.get(key)
            return e is not None and e.version == expected_version and e.expires_at > self._clock()

        try:
            while True:
                res = await self._submit_and_confirm_normal(
                    bot, pid, qq, current_flag, current_entry.remark, is_still_valid=req_still_valid
                )
                if res.status == "revoked":
                    return
                if res.status == "approved":
                    async with self._lock:
                        saved = self._consume_approved(
                            pid, qq, "normal", res.submitted_flag, self._clock()
                        )
                    self._info(f"[friend-whitelist] 已自动通过预授权好友 {qq}")
                    suffix = self._format_remark_suffix(
                        current_entry.remark, res.remark_applied
                    )
                    msg = f"已自动通过预授权好友 {qq} 的申请{suffix}。"
                    if current_comment:
                        msg += f"\n验证消息：{current_comment}"
                    if not saved:
                        msg += "\n警告：状态文件保存失败，重启后可能残留旧记录。"
                    await self._safe_notify(
                        notify, current_entry.added_by_umo or None, pid, msg
                    )
                    return

                if res.status == "submitted":
                    async with self._lock:
                        self._mark_processed(
                            pid, qq, "normal", res.submitted_flag, self._clock()
                        )
                        self._pop_pending_if_flag(key, current_flag)
                        e = self.store.state.whitelist.get(key)
                        if e is not None and e.version == expected_version:
                            e.awaiting_confirm = True
                        self._safe_save()
                    msg = (
                        f"已提交预授权好友 {qq} 的通过请求，但暂未在好友列表中确认"
                        "（可能同步延迟或底层失败），可稍后执行 /friend-whitelist scan 复核。"
                    )
                    await self._safe_notify(
                        notify, current_entry.added_by_umo or None, pid, msg
                    )
                    return

                if res.status == "not_found":
                    async with self._lock:
                        if self._pop_pending_if_flag(key, current_flag):
                            self._safe_save()
                        nxt = self.store.state.pending.get(key)
                        refreshed = self.store.state.whitelist.get(key)
                    if (
                        nxt is not None
                        and nxt.flag != current_flag
                        and not self._is_processed(pid, qq, "normal", nxt.flag)
                        and refreshed is not None
                        and req_still_valid()
                    ):
                        current_flag = nxt.flag
                        current_comment = nxt.comment
                        current_entry = refreshed
                        continue
                    self._warn(f"[friend-whitelist] {qq} 的好友申请已失效或已被处理")
                    return

                fail_now = self._clock()
                async with self._lock:
                    cur = self.store.state.pending.get(key)
                    if cur and cur.flag == current_flag:
                        cur.last_failed_at = fail_now
                        cur.last_notified_at = fail_now
                        self._safe_save()
                    nxt = self.store.state.pending.get(key)
                    refreshed = self.store.state.whitelist.get(key)
                if (
                    res.status == "failed"
                    and nxt is not None
                    and nxt.flag != current_flag
                    and not self._is_processed(pid, qq, "normal", nxt.flag)
                    and refreshed is not None
                    and req_still_valid()
                ):
                    current_flag = nxt.flag
                    current_comment = nxt.comment
                    current_entry = refreshed
                    continue
                if res.status == "collision":
                    msg = (
                        f"预授权好友 {qq} 的申请 flag 与其他 QQ 冲突（NapCat 按 reqTime 匹配，存在误通过风险），"
                        "已暂停自动通过，请在 QQ 客户端人工处理。"
                    )
                else:
                    msg = (
                        f"预授权好友 {qq} 发起了申请，但自动通过失败：{res.error}\n"
                        f"验证消息：{current_comment or '无'}\n"
                        "可稍后执行 /friend-whitelist scan 重试。"
                    )
                await self._safe_notify(
                    notify, current_entry.added_by_umo or None, pid, msg
                )
                return
        finally:
            self._finish_approving(key)

    async def _safe_notify(
        self,
        notify: NotifyCallback,
        preferred_umo: str | None,
        platform_id: str,
        message: str,
    ) -> None:
        try:
            await notify(preferred_umo, platform_id, message)
        except Exception as exc:
            self._warn(f"[friend-whitelist] 通知管理员失败: {format_error_brief(exc)}")
