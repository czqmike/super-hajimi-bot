#!/usr/bin/env python3
"""Host-side NapCat circuit-breaker guardian and SMTP alert notifier.

Protects the QQ account from reconnect/QR storms by distinguishing:
- Server kicks / risk restrictions ([KickedOffLine], serverErrorCode 168, KickNTEvent)
- Password-login verification / failure (140022008/140022010/140022011, captcha, device check)
- Unattended QR refresh storms (ErrType: 1 ErrCode: 3 repeated)
- Pure network disconnects (1006514 / EventChecker Failed without KickedOffLine)

On hard kick or storm, stops the napcat container gracefully, enters a
persistent cooldown (120 min daytime / 180 min 02:00-07:00 Beijing time),
logs a sanitized alert, and emails the configured recipient.

For ordinary KickedOffLine trips only, once the cooldown expires, performs at
most one bounded `docker start napcat` auto-recovery attempt (relying on
NapCat's ACCOUNT + NAPCAT_QUICK_PASSWORD_MD5 fallback, capped at 1/24h). Any
captcha, device verification, password failure, QR fallback, hard risk, or
timeout immediately re-trips the circuit breaker, stops napcat, and emails an
alert without retrying again.
"""

from __future__ import annotations

import argparse
import dataclasses
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

CST = timezone(timedelta(hours=8))

STACK_DIR = Path("/home/ubuntu/astrbot-stack")
CONTAINER_NAME = "napcat"
STATE_DIR = Path("/var/lib/hajimi-napcat-guardian")
STATE_PATH = STATE_DIR / "state.json"
ALERTS_LOG_PATH = STATE_DIR / "alerts.jsonl"
SMTP_CONFIG_PATH = Path("/etc/hajimi-napcat-guardian/smtp.json")
WEBUI_CONFIG_PATH = STACK_DIR / "napcat/config/webui.json"
WEBUI_BASE_URL = "http://127.0.0.1:6099/api/"

DEFAULT_TO_EMAIL = "alert@example.com"
DAY_COOLDOWN_SECONDS = 120 * 60
NIGHT_COOLDOWN_SECONDS = 180 * 60
NIGHT_START_HOUR = 2
NIGHT_END_HOUR = 7

QUICK_LOGIN_GRACE_SECONDS = 45
QR_TIMEOUT_WINDOW_SECONDS = 15 * 60
QR_TIMEOUT_TRIP_THRESHOLD = 3

NET_VERIFY_DELAY_SECONDS = 20
NET_RESTART_MIN_INTERVAL = 600
NET_RESTART_MAX_PER_HOUR = 3
NET_RECOVER_WAIT_SECONDS = 60
EMAIL_DEDUP_SECONDS = 900
STATUS_POLL_INTERVAL = 60

AUTO_RECOVERABLE_REASONS = frozenset(
    {
        "kicked_offline_quick_login_failed",
        "kicked_offline_grace_expired",
    }
)
AUTO_RECOVERY_MAX_PER_DAY = 1
AUTO_RECOVERY_WINDOW_SECONDS = 24 * 3600
AUTO_RECOVERY_TIMEOUT_SECONDS = 90
MANUAL_VERIFY_GRACE_SECONDS = 300

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
QR_URL_RE = re.compile(r"https?://txz\.qq\.com/\S+", re.IGNORECASE)
ANY_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
SECRET_KV_RE = re.compile(
    r"(token|password|passwd|secret|passkey|credential|authorization)([\"':=\s]+)[^\s,\"'}]+",
    re.IGNORECASE,
)

# Log event patterns
KICKED_OFFLINE_RE = re.compile(r"\[KickedOffLine\]|当前登录已失效")
HARD_RISK_RE = re.compile(
    r'"serverErrorCode"\s*:\s*168|近期存在安全风险|部分功能使用受限|账号已被冻结|暂时无法登录|KickNTEvent|已在另一台终端登录'
)
PASSWORD_VERIFY_RE = re.compile(
    r"140022008|140022010|140022011|"
    r"需要验证码|新设备需要扫码验证|异常设备需要验证|"
    r"密码回退需要验证码|密码回退需要新设备验证|"
    r"自动密码回退登录需要验证码|自动密码回退登录需要新设备验证|"
    r"验证码登录后需要新设备验证|新设备验证后需要异常设备验证"
)
PASSWORD_FAIL_RE = re.compile(
    r"密码回退登录失败|密码登录失败|密码登录发生错误|"
    r"自动密码回退登录失败|自动密码回退登录异常|"
    r"新设备验证登录失败|NAPCAT_QUICK_PASSWORD_MD5 格式无效"
)
QR_PROMPT_RE = re.compile(r"请扫描下面的二维码|将使用二维码登录方式")
QR_TIMEOUT_RE = re.compile(r"Login Error,\s*ErrType:\s*1\s+ErrCode:\s*3")
QUICK_LOGIN_FAIL_RE = re.compile(
    r"quick login failed|用户身份已失效|快速登录失败|Login Error\s*,\s*ErrInfo",
    re.IGNORECASE,
)
NET_DISCONNECT_RE = re.compile(r"EventChecker Failed|1006514|网络连接异常")
ONLINE_READY_RE = re.compile(r"OneBot11 适配器初始化完成")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
LOG = logging.getLogger("hajimi-napcat-guardian")


def now_cst(epoch: float | None = None) -> datetime:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=CST)


def fmt_cst(epoch: float | None) -> str:
    if not epoch:
        return "-"
    return now_cst(epoch).strftime("%Y-%m-%d %H:%M:%S CST")


def sanitize_line(text: str, max_len: int = 240) -> str:
    clean = ANSI_RE.sub("", text).strip()
    clean = QR_URL_RE.sub("<QR_URL_REDACTED>", clean)
    clean = ANY_URL_RE.sub("<URL_REDACTED>", clean)
    clean = SECRET_KV_RE.sub(r"\1\2<REDACTED>", clean)
    if len(clean) > max_len:
        clean = clean[: max_len - 3] + "..."
    return clean


def compute_cooldown_seconds(now_epoch: float | None = None) -> int:
    dt = now_cst(now_epoch)
    if NIGHT_START_HOUR <= dt.hour < NIGHT_END_HOUR:
        return NIGHT_COOLDOWN_SECONDS
    return DAY_COOLDOWN_SECONDS


@dataclasses.dataclass
class GuardianState:
    cooldown_until: float = 0.0
    last_trip_at: float = 0.0
    last_trip_reason: str = ""
    last_trip_excerpt: str = ""
    last_email_at: float = 0.0
    last_email_reason: str = ""
    last_email_status: str = ""
    net_restart_timestamps: list[float] = dataclasses.field(default_factory=list)
    total_trips: int = 0
    total_net_restarts: int = 0
    last_online_confirmed_at: float = 0.0
    auto_recovery_timestamps: list[float] = dataclasses.field(default_factory=list)
    last_auto_recovery_at: float = 0.0
    last_auto_recovery_for_trip_at: float = 0.0
    last_auto_recovery_result: str = ""
    total_auto_recoveries: int = 0

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "GuardianState":
        valid = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid}
        if not isinstance(filtered.get("net_restart_timestamps", []), list):
            filtered["net_restart_timestamps"] = []
        if not isinstance(filtered.get("auto_recovery_timestamps", []), list):
            filtered["auto_recovery_timestamps"] = []
        return cls(**filtered)


def load_state(path: Path = STATE_PATH) -> GuardianState:
    try:
        if path.exists():
            return GuardianState.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        LOG.warning("Failed to load state %s: %s", path, exc)
    return GuardianState()


def save_state(state: GuardianState, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def append_alert_log(record: dict, path: Path = ALERTS_LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    os.chmod(path, 0o600)


def load_smtp_config(path: Path = SMTP_CONFIG_PATH) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def smtp_configured(cfg: dict) -> tuple[bool, str]:
    if not cfg:
        return False, "smtp_config_missing"
    if not cfg.get("enabled", True):
        return False, "smtp_disabled"
    for key in ("smtp_host", "smtp_port", "username", "password", "to_email"):
        val = cfg.get(key)
        if val in (None, ""):
            return False, f"missing_{key}"
    return True, "ready"


def send_alert_email(
    subject: str,
    body: str,
    cfg: dict | None = None,
    timeout: int = 20,
) -> tuple[bool, str]:
    cfg = load_smtp_config() if cfg is None else cfg
    ok, status = smtp_configured(cfg)
    if not ok:
        return False, f"skipped:{status}"

    msg = EmailMessage()
    from_addr = cfg.get("from_email") or cfg["username"]
    to_addr = cfg["to_email"]
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)

    host = str(cfg["smtp_host"])
    port = int(cfg["smtp_port"])
    use_ssl = bool(cfg.get("use_ssl", port == 465))
    use_starttls = bool(cfg.get("use_starttls", port == 587 and not use_ssl))
    username = str(cfg["username"])
    password = str(cfg["password"])

    try:
        if use_ssl:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as server:
                if username:
                    server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                server.ehlo()
                if use_starttls:
                    ctx = ssl.create_default_context()
                    server.starttls(context=ctx)
                    server.ehlo()
                if username and password:
                    server.login(username, password)
                server.send_message(msg)
        return True, f"sent_to:{to_addr}"
    except Exception as exc:
        return False, f"smtp_error:{type(exc).__name__}:{exc}"


def build_alert_email(
    reason: str,
    excerpt: str,
    triggered_at: float,
    cooldown_until: float,
    container_stopped: bool,
) -> tuple[str, str]:
    cooldown_mins = max(1, int(round((cooldown_until - triggered_at) / 60.0)))
    host_label = socket.gethostname()
    subject = f"【哈基米bot】NapCat 已触发风控熔断停止（{reason}）"
    if reason in AUTO_RECOVERABLE_REASONS:
        auto_note = (
            "冷却期结束后，守护服务将自动拉起 napcat 尝试 1 次密码回退登录（24 小时内最多 1 次）；"
            "若遇到验证码/新设备验证/失败将立即再次熔断停机并发送邮件。"
        )
    elif reason.startswith("auto_password_login_"):
        auto_note = (
            "本次为普通掉线冷却结束后的单次自动密码回退登录失败，已立即熔断停机，"
            "后续不会再次自动重登，请人工处理。"
        )
    else:
        auto_note = "该熔断原因不会触发自动重登，请先确认账号安全状态后再人工恢复。"

    lines = [
        "哈基米 NapCat 守护服务已触发防刷码/防封号熔断机制。",
        "",
        f"- 触发时间：{fmt_cst(triggered_at)}",
        f"- 触发原因：{reason}",
        f"- 容器处置：{'已优雅停止 napcat 容器' if container_stopped else '尝试停止 napcat 容器失败，请立即人工检查'}",
        f"- 自动恢复：{auto_note}",
        f"- 建议冷却：至 {fmt_cst(cooldown_until)}（共 {cooldown_mins} 分钟）",
        f"- 宿主机名：{host_label}",
        f"- 脱敏日志：{sanitize_line(excerpt)}",
        "",
        "建议处理步骤：",
        "1. 保持冷却，切勿在冷却期内反复重启容器或连续扫码。",
        "2. 打开手机 QQ 搜索「QQ安全中心」公众号或访问 aq.qq.com，查看是否存在 168 限制/异常提示并先完成解除。",
        "3. 冷却结束并确认账号正常后，在本地打开隧道（~/Opts/hajimi/tunnel.sh），",
        "   然后在服务器手工启动 napcat（sudo docker compose -f /home/ubuntu/astrbot-stack/compose.yaml -f /home/ubuntu/astrbot-stack/compose.override.yaml start napcat），",
        "   再通过 http://127.0.0.1:16099/webui/ 完成单次登录授权。",
        "4. 如需查看或清除熔断状态（清除冷却同时会取消待执行的自动重登），可执行：",
        "   sudo /usr/local/libexec/hajimi-napcat-guardian.py --status",
        "   sudo /usr/local/libexec/hajimi-napcat-guardian.py --clear-cooldown",
    ]
    return subject, "\n".join(lines) + "\n"


DOCKER_BIN = shutil.which("docker") or "/usr/bin/docker"


def docker_is_running(container: str = CONTAINER_NAME) -> bool:
    proc = subprocess.run(
        [DOCKER_BIN, "inspect", "-f", "{{.State.Running}}", container],
        capture_output=True,
        text=True,
        timeout=15,
    )
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def docker_start_napcat(container: str = CONTAINER_NAME, timeout_sec: int = 30) -> bool:
    proc = subprocess.run(
        [DOCKER_BIN, "start", container],
        capture_output=True,
        text=True,
        timeout=timeout_sec,
    )
    return proc.returncode == 0


def docker_stop_napcat(container: str = CONTAINER_NAME, timeout_sec: int = 20) -> bool:
    proc = subprocess.run(
        [DOCKER_BIN, "stop", "-t", str(timeout_sec), container],
        capture_output=True,
        text=True,
        timeout=timeout_sec + 15,
    )
    return proc.returncode == 0


def docker_restart_napcat(container: str = CONTAINER_NAME, timeout_sec: int = 20) -> bool:
    proc = subprocess.run(
        [DOCKER_BIN, "restart", "-t", str(timeout_sec), container],
        capture_output=True,
        text=True,
        timeout=timeout_sec + 25,
    )
    return proc.returncode == 0


def query_napcat_login_status(
    webui_config_path: Path = WEBUI_CONFIG_PATH,
    base_url: str = WEBUI_BASE_URL,
    timeout: int = 10,
) -> dict | None:
    try:
        token = json.loads(webui_config_path.read_text(encoding="utf-8"))["token"]
    except Exception:
        return None

    def _post(endpoint: str, payload: dict, cred: str | None = None) -> dict:
        headers = {"Content-Type": "application/json"}
        if cred:
            headers["Authorization"] = f"Bearer {cred}"
        req = urllib.request.Request(
            base_url + endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        auth_hash = hashlib.sha256((token + ".napcat").encode("utf-8")).hexdigest()
        auth = _post("auth/login", {"hash": auth_hash})
        cred = (auth.get("data") or {}).get("Credential")
        if auth.get("code") != 0 or not cred:
            return None
        res = _post("QQLogin/CheckLoginStatus", {}, cred=cred)
        if res.get("code") != 0:
            return None
        data = res.get("data") or {}
        return {
            key: data.get(key)
            for key in (
                "isLogin",
                "isOffline",
                "loginPhase",
                "qrLoginAccepted",
                "coreReady",
                "loginError",
            )
        }
    except Exception:
        return None


class CircuitBreakerController:
    """Pure-ish decision & state controller for unit testing and daemon execution."""

    def __init__(
        self,
        state: GuardianState | None = None,
        state_path: Path = STATE_PATH,
        alerts_log_path: Path = ALERTS_LOG_PATH,
        smtp_config_loader=load_smtp_config,
        stop_fn=docker_stop_napcat,
        start_fn=docker_start_napcat,
        restart_fn=docker_restart_napcat,
        status_fn=query_napcat_login_status,
        email_fn=send_alert_email,
        clock_fn=time.time,
    ) -> None:
        self.state = state if state is not None else load_state(state_path)
        self.state_path = state_path
        self.alerts_log_path = alerts_log_path
        self.smtp_config_loader = smtp_config_loader
        self.stop_fn = stop_fn
        self.start_fn = start_fn
        self.restart_fn = restart_fn
        self.status_fn = status_fn
        self.email_fn = email_fn
        self.clock_fn = clock_fn

        self.lock = threading.Lock()
        self._state_mtime: float = self._read_state_mtime()
        self.pending_kick_at: float | None = None
        self.pending_kick_excerpt: str = ""
        self.qr_timeout_epochs: list[float] = []
        self.pending_net_error_at: float | None = None
        self.pending_net_excerpt: str = ""
        self.pending_net_recover_at: float | None = None
        self.pending_auto_recovery_at: float | None = None
        self.pending_manual_verify_at: float | None = None
        self.pending_manual_verify_excerpt: str = ""

    def _read_state_mtime(self) -> float:
        try:
            return self.state_path.stat().st_mtime
        except OSError:
            return 0.0

    def _save_state_locked(self) -> None:
        save_state(self.state, self.state_path)
        self._state_mtime = self._read_state_mtime()

    def sync_external_state(self) -> None:
        """Pick up external CLI updates such as --clear-cooldown."""
        mtime = self._read_state_mtime()
        if mtime > self._state_mtime and self.state_path.exists():
            with self.lock:
                self.state = load_state(self.state_path)
                self._state_mtime = mtime
                LOG.info("Reloaded guardian state after external modification.")

    def in_cooldown(self, now: float | None = None) -> bool:
        t = self.clock_fn() if now is None else now
        return self.state.cooldown_until > t

    def clear_pending(self) -> None:
        self.pending_kick_at = None
        self.pending_kick_excerpt = ""
        self.qr_timeout_epochs.clear()
        self.pending_net_error_at = None
        self.pending_net_excerpt = ""
        self.pending_net_recover_at = None
        self.pending_auto_recovery_at = None
        self.pending_manual_verify_at = None
        self.pending_manual_verify_excerpt = ""

    def can_auto_recover(self, now: float | None = None) -> tuple[bool, str]:
        t = self.clock_fn() if now is None else now
        if self.state.last_trip_at <= 0:
            return False, "no_prior_trip"
        if self.state.last_trip_reason not in AUTO_RECOVERABLE_REASONS:
            return False, "reason_not_auto_recoverable"
        if self.state.cooldown_until <= 0:
            return False, "cooldown_already_cleared"
        if t < self.state.cooldown_until:
            return False, "in_cooldown"
        if (
            self.state.last_auto_recovery_for_trip_at > 0
            and abs(self.state.last_auto_recovery_for_trip_at - self.state.last_trip_at) < 1e-6
        ):
            return False, "already_attempted_for_trip"
        recent = [
            ts
            for ts in self.state.auto_recovery_timestamps
            if (t - ts) < AUTO_RECOVERY_WINDOW_SECONDS
        ]
        if len(recent) >= AUTO_RECOVERY_MAX_PER_DAY:
            return False, "rate_limit_24h"
        return True, "allowed"

    def maybe_auto_recover(self) -> tuple[bool, str]:
        """When napcat is stopped and an ordinary KickedOffLine cooldown expires, start napcat once."""
        self.sync_external_state()
        now = self.clock_fn()
        with self.lock:
            allowed, why = self.can_auto_recover(now)
            if not allowed:
                return False, why
            trip_at = self.state.last_trip_at
            trip_reason = self.state.last_trip_reason
            recent = [
                ts
                for ts in self.state.auto_recovery_timestamps
                if (now - ts) < AUTO_RECOVERY_WINDOW_SECONDS
            ]
            recent.append(now)
            self.state.auto_recovery_timestamps = recent
            self.state.last_auto_recovery_at = now
            self.state.last_auto_recovery_for_trip_at = trip_at
            self.state.last_auto_recovery_result = "starting"
            self.state.total_auto_recoveries += 1
            self.clear_pending()
            self.pending_auto_recovery_at = now
            self._save_state_locked()

        since_iso = datetime.fromtimestamp(max(0.0, now - 1.0), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        LOG.info(
            "Cooldown expired for %s; starting %s once for password-fallback auto-recovery.",
            trip_reason,
            CONTAINER_NAME,
        )
        append_alert_log(
            {
                "ts": fmt_cst(now),
                "epoch": now,
                "action": "auto_recovery_started",
                "trigger_trip_at": fmt_cst(trip_at),
                "trigger_trip_reason": trip_reason,
            },
            self.alerts_log_path,
        )
        started = False
        err_detail = ""
        try:
            started = bool(self.start_fn())
        except Exception as exc:
            err_detail = f"{type(exc).__name__}:{exc}"
            LOG.error("Auto-recovery start failed: %s", exc)
        if not started:
            excerpt = f"docker start {CONTAINER_NAME} failed"
            if err_detail:
                excerpt += f": {err_detail}"
            self.trip_breaker("auto_password_login_start_failed", excerpt)
            return False, "start_failed"
        return True, since_iso

    def record_online_confirmed(self) -> None:
        with self.lock:
            now = self.clock_fn()
            changed = False
            was_auto_recovery = self.pending_auto_recovery_at is not None
            if was_auto_recovery:
                LOG.info("Auto-recovery login succeeded; NapCat is back online.")
                self.pending_auto_recovery_at = None
                self.state.last_auto_recovery_result = "succeeded"
                append_alert_log(
                    {
                        "ts": fmt_cst(now),
                        "epoch": now,
                        "action": "auto_recovery_succeeded",
                    },
                    self.alerts_log_path,
                )
                changed = True
            if self.pending_kick_at is not None:
                LOG.info("NapCat recovered online within grace window.")
                self.pending_kick_at = None
                self.pending_kick_excerpt = ""
            if self.qr_timeout_epochs:
                self.qr_timeout_epochs.clear()
            if self.pending_net_error_at is not None:
                self.pending_net_error_at = None
                self.pending_net_excerpt = ""
            if self.pending_net_recover_at is not None:
                self.pending_net_recover_at = None
            if self.pending_manual_verify_at is not None:
                self.pending_manual_verify_at = None
                self.pending_manual_verify_excerpt = ""
            if self.state.cooldown_until > 0:
                LOG.info(
                    "%s confirmed online; clearing cooldown.",
                    "Auto recovery" if was_auto_recovery else "Manual recovery",
                )
                self.state.cooldown_until = 0.0
                changed = True
            if now - self.state.last_online_confirmed_at >= 300 or changed:
                self.state.last_online_confirmed_at = now
                self._save_state_locked()

    def trip_breaker(self, reason: str, excerpt: str) -> dict:
        with self.lock:
            now = self.clock_fn()
            if self.state.last_trip_at > 0 and (now - self.state.last_trip_at) < 30:
                return {
                    "ts": fmt_cst(now),
                    "epoch": now,
                    "action": "trip_deduplicated_recent",
                    "reason": reason,
                }
            cooldown_sec = compute_cooldown_seconds(now)
            cooldown_until = now + cooldown_sec
            stopped = False
            try:
                stopped = bool(self.stop_fn())
            except Exception as exc:
                LOG.error("Error stopping container on trip (%s): %s", reason, exc)

            if self.pending_auto_recovery_at is not None:
                self.state.last_auto_recovery_result = f"failed:{reason}"
            self.state.cooldown_until = max(self.state.cooldown_until, cooldown_until)
            self.state.last_trip_at = now
            self.state.last_trip_reason = reason
            self.state.last_trip_excerpt = sanitize_line(excerpt)
            self.state.total_trips += 1
            self.clear_pending()

            should_email = (
                (now - self.state.last_email_at) >= EMAIL_DEDUP_SECONDS
                or self.state.last_email_reason != reason
            )
            email_status = "deduplicated"
            if should_email:
                subject, body = build_alert_email(
                    reason=reason,
                    excerpt=excerpt,
                    triggered_at=now,
                    cooldown_until=self.state.cooldown_until,
                    container_stopped=stopped,
                )
                cfg = self.smtp_config_loader()
                ok, email_status = self.email_fn(subject, body, cfg)
                if ok:
                    self.state.last_email_at = now
                    self.state.last_email_reason = reason
                self.state.last_email_status = email_status
            else:
                self.state.last_email_status = email_status

            self._save_state_locked()
            record = {
                "ts": fmt_cst(now),
                "epoch": now,
                "action": "circuit_breaker_trip",
                "reason": reason,
                "excerpt": sanitize_line(excerpt),
                "container_stopped": stopped,
                "cooldown_until": fmt_cst(self.state.cooldown_until),
                "cooldown_minutes": int(round(cooldown_sec / 60)),
                "email_status": email_status,
            }
            append_alert_log(record, self.alerts_log_path)
            LOG.error(
                "CIRCUIT BREAKER TRIPPED: reason=%s stopped=%s cooldown_until=%s email=%s",
                reason,
                stopped,
                record["cooldown_until"],
                email_status,
            )
            return record

    def can_net_restart(self, now: float) -> tuple[bool, str]:
        if self.in_cooldown(now):
            return False, "in_cooldown"
        recent = [ts for ts in self.state.net_restart_timestamps if now - ts < 3600]
        self.state.net_restart_timestamps = recent
        if recent and (now - recent[-1]) < NET_RESTART_MIN_INTERVAL:
            return False, "rate_limit_10m"
        if len(recent) >= NET_RESTART_MAX_PER_HOUR:
            return False, "rate_limit_1h"
        return True, "allowed"

    def process_log_line(self, raw_line: str) -> str | None:
        clean = sanitize_line(raw_line, max_len=400)
        if not clean:
            return None
        now = self.clock_fn()

        if ONLINE_READY_RE.search(clean):
            self.record_online_confirmed()
            return "online_ready"

        if HARD_RISK_RE.search(clean):
            self.trip_breaker("hard_risk_or_168_or_multidevice", clean)
            return "tripped_hard_risk"

        if PASSWORD_VERIFY_RE.search(clean):
            if self.pending_auto_recovery_at is not None:
                self.trip_breaker("auto_password_login_verify_required", clean)
                return "tripped_auto_password_verify"
            if self.pending_kick_at is not None or self.pending_net_recover_at is not None:
                self.trip_breaker("password_login_verify_required", clean)
                return "tripped_password_verify"
            with self.lock:
                if self.pending_manual_verify_at is None:
                    self.pending_manual_verify_at = now
                    self.pending_manual_verify_excerpt = clean
                    LOG.warning(
                        "Password login requires manual verification; allowing %ds WebUI grace window.",
                        MANUAL_VERIFY_GRACE_SECONDS,
                    )
            return "manual_verify_grace_started"

        if PASSWORD_FAIL_RE.search(clean):
            if self.pending_auto_recovery_at is not None:
                self.trip_breaker("auto_password_login_failed", clean)
                return "tripped_auto_password_failed"
            if self.pending_kick_at is not None or self.pending_net_recover_at is not None:
                self.trip_breaker("password_login_failed", clean)
                return "tripped_password_failed"
            with self.lock:
                if self.pending_manual_verify_at is None:
                    self.pending_manual_verify_at = now
                    self.pending_manual_verify_excerpt = clean
                    LOG.warning(
                        "Password fallback failed during manual start; allowing %ds WebUI/QR grace window.",
                        MANUAL_VERIFY_GRACE_SECONDS,
                    )
            return "manual_password_fail_grace_started"

        if KICKED_OFFLINE_RE.search(clean):
            if self.pending_auto_recovery_at is not None:
                self.trip_breaker("auto_password_login_kicked_offline", clean)
                return "tripped_auto_password_kicked"
            with self.lock:
                if self.pending_kick_at is None:
                    self.pending_kick_at = now
                    self.pending_kick_excerpt = clean
                    LOG.warning(
                        "Detected KickedOffLine; allowing single %ds quick-login grace window.",
                        QUICK_LOGIN_GRACE_SECONDS,
                    )
                    return "kick_grace_started"
            self.trip_breaker("repeated_kicked_offline", clean)
            return "tripped_repeated_kick"

        if self.pending_auto_recovery_at is not None:
            if QR_PROMPT_RE.search(clean):
                self.trip_breaker("auto_password_login_fell_back_to_qr", clean)
                return "tripped_auto_password_fallback_qr"

        if self.pending_kick_at is not None:
            if QUICK_LOGIN_FAIL_RE.search(clean) or QR_PROMPT_RE.search(clean):
                self.trip_breaker(
                    "kicked_offline_quick_login_failed",
                    f"{self.pending_kick_excerpt} || {clean}",
                )
                return "tripped_kick_fallback_qr"

        if QR_TIMEOUT_RE.search(clean):
            with self.lock:
                self.qr_timeout_epochs = [
                    ts
                    for ts in self.qr_timeout_epochs
                    if now - ts <= QR_TIMEOUT_WINDOW_SECONDS
                ]
                self.qr_timeout_epochs.append(now)
                count = len(self.qr_timeout_epochs)
            if count >= QR_TIMEOUT_TRIP_THRESHOLD:
                self.trip_breaker(
                    f"qr_refresh_storm_{count}x",
                    f"Consecutive QR timeouts ({count}x within 15m): {clean}",
                )
                return "tripped_qr_storm"
            return f"qr_timeout_{count}"

        if (
            NET_DISCONNECT_RE.search(clean)
            and self.pending_kick_at is None
            and self.pending_auto_recovery_at is None
        ):
            with self.lock:
                if self.pending_net_error_at is None:
                    self.pending_net_error_at = now
                    self.pending_net_excerpt = clean
                    LOG.warning(
                        "Detected network disconnect signal (%s); scheduling verification in %ds.",
                        clean[:120],
                        NET_VERIFY_DELAY_SECONDS,
                    )
                    return "net_verify_scheduled"
        return None

    def tick(self) -> str | None:
        now = self.clock_fn()

        # 0. Check post-cooldown auto-recovery timeout
        if (
            self.pending_auto_recovery_at is not None
            and (now - self.pending_auto_recovery_at) >= AUTO_RECOVERY_TIMEOUT_SECONDS
        ):
            st = self.status_fn()
            if st and st.get("isLogin") and st.get("coreReady") and not st.get("isOffline"):
                self.record_online_confirmed()
                return "auto_recovery_confirmed_by_status"
            excerpt = f"Auto password login did not come online within {AUTO_RECOVERY_TIMEOUT_SECONDS}s"
            if st and st.get("loginError"):
                excerpt += f" | loginError={st.get('loginError')}"
            self.trip_breaker("auto_password_login_timeout", excerpt)
            return "tripped_auto_password_timeout"

        # 0b. Check manual WebUI verification grace timeout
        if (
            self.pending_manual_verify_at is not None
            and (now - self.pending_manual_verify_at) >= MANUAL_VERIFY_GRACE_SECONDS
        ):
            st = self.status_fn()
            if st and st.get("isLogin") and st.get("coreReady") and not st.get("isOffline"):
                self.record_online_confirmed()
                return "manual_verify_confirmed_by_status"
            excerpt = self.pending_manual_verify_excerpt
            if st and st.get("loginError"):
                excerpt += f" | loginError={st.get('loginError')}"
            self.trip_breaker("password_login_verify_timeout", excerpt)
            return "tripped_manual_verify_timeout"

        # 0c. Check unattended network-restart recovery timeout
        if (
            self.pending_net_recover_at is not None
            and (now - self.pending_net_recover_at) >= NET_RECOVER_WAIT_SECONDS
        ):
            st = self.status_fn()
            if st and st.get("isLogin") and st.get("coreReady") and not st.get("isOffline"):
                self.record_online_confirmed()
                return "net_recovered_by_status"
            self.pending_net_recover_at = None

        # 1. Check KickedOffLine grace timeout
        if (
            self.pending_kick_at is not None
            and (now - self.pending_kick_at) >= QUICK_LOGIN_GRACE_SECONDS
        ):
            st = self.status_fn()
            if st and st.get("isLogin") and st.get("coreReady"):
                self.record_online_confirmed()
                return "kick_recovered_by_status"
            excerpt = self.pending_kick_excerpt
            if st and st.get("loginError"):
                excerpt += f" | loginError={st.get('loginError')}"
            self.trip_breaker("kicked_offline_grace_expired", excerpt)
            return "tripped_kick_grace_expired"

        # 2. Check pending network disconnect verification
        if (
            self.pending_net_error_at is not None
            and (now - self.pending_net_error_at) >= NET_VERIFY_DELAY_SECONDS
        ):
            excerpt = self.pending_net_excerpt
            with self.lock:
                self.pending_net_error_at = None
                self.pending_net_excerpt = ""
            st = self.status_fn()
            if st and st.get("isLogin") and not st.get("isOffline"):
                return "net_false_alarm_still_online"
            allowed, why = self.can_net_restart(now)
            if not allowed:
                self.trip_breaker(f"network_disconnect_{why}", excerpt)
                return f"tripped_net_{why}"
            LOG.warning("Verified network disconnect; performing single bounded restart.")
            ok = False
            try:
                ok = bool(self.restart_fn())
            except Exception as exc:
                LOG.error("Network recovery restart failed: %s", exc)
            with self.lock:
                self.state.net_restart_timestamps.append(now)
                self.state.total_net_restarts += 1
                self._save_state_locked()
            if not ok:
                self.trip_breaker("network_restart_failed", excerpt)
                return "tripped_net_restart_failed"
            self.pending_net_recover_at = now
            return "net_restarted"

        return None

    def poll_status_once(self) -> str | None:
        st = self.status_fn()
        if not st:
            return None
        if st.get("isLogin") and st.get("coreReady") and not st.get("isOffline"):
            self.record_online_confirmed()
            return "status_online"
        login_err = str(st.get("loginError") or "")
        if login_err and HARD_RISK_RE.search(login_err):
            self.trip_breaker("status_poll_hard_risk", login_err)
            return "tripped_status_hard_risk"
        if self.pending_auto_recovery_at is not None and login_err:
            if PASSWORD_VERIFY_RE.search(login_err):
                self.trip_breaker("auto_password_login_verify_required", login_err)
                return "tripped_status_auto_password_verify"
            if PASSWORD_FAIL_RE.search(login_err):
                self.trip_breaker("auto_password_login_failed", login_err)
                return "tripped_status_auto_password_failed"
        return "status_not_logged_in"


def run_daemon() -> int:
    stop_event = threading.Event()

    def _handle_sig(_signum, _frame):
        LOG.info("Guardian received termination signal; exiting.")
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    ctrl = CircuitBreakerController()
    LOG.info(
        "Guardian started (container=%s, cooldown_active=%s, smtp=%s)",
        CONTAINER_NAME,
        ctrl.in_cooldown(),
        smtp_configured(load_smtp_config())[1],
    )

    last_poll = 0.0
    pending_since_iso: str | None = None
    while not stop_event.is_set():
        if not docker_is_running(CONTAINER_NAME):
            if ctrl.pending_auto_recovery_at is not None:
                ctrl.trip_breaker(
                    "auto_password_login_container_exited",
                    "napcat container exited before login completed during auto-recovery",
                )
            ctrl.clear_pending()
            started, detail = ctrl.maybe_auto_recover()
            if not started:
                stop_event.wait(10.0)
                continue
            pending_since_iso = detail

        since_iso = pending_since_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        pending_since_iso = None
        LOG.info("Attaching to %s logs since %s", CONTAINER_NAME, since_iso)
        proc = subprocess.Popen(
            [DOCKER_BIN, "logs", "-f", "--since", since_iso, CONTAINER_NAME],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )

        # Background ticker & periodic status poller while streaming logs
        stream_done = threading.Event()

        def _watcher():
            nonlocal last_poll
            while not stop_event.is_set() and not stream_done.is_set():
                try:
                    ctrl.tick()
                    now = time.time()
                    if now - last_poll >= STATUS_POLL_INTERVAL:
                        last_poll = now
                        if docker_is_running(CONTAINER_NAME):
                            ctrl.poll_status_once()
                except Exception as exc:
                    LOG.warning("Guardian watcher tick error: %s", exc)
                stop_event.wait(5.0)

        t = threading.Thread(target=_watcher, daemon=True)
        t.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop_event.is_set():
                    break
                ctrl.process_log_line(line)
        finally:
            stream_done.set()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            t.join(timeout=2)

        if not stop_event.is_set():
            stop_event.wait(5.0)

    return 0


def cmd_status() -> int:
    state = load_state()
    smtp_cfg = load_smtp_config()
    smtp_ok, smtp_state = smtp_configured(smtp_cfg)
    running = docker_is_running(CONTAINER_NAME)
    login_status = query_napcat_login_status() if running else None
    now = time.time()
    ctrl = CircuitBreakerController(state=state)
    auto_ok, auto_reason = ctrl.can_auto_recover(now)
    out = {
        "now": fmt_cst(now),
        "container_running": running,
        "napcat_login_status": login_status,
        "in_cooldown": state.cooldown_until > now,
        "cooldown_until": fmt_cst(state.cooldown_until),
        "last_trip_at": fmt_cst(state.last_trip_at),
        "last_trip_reason": state.last_trip_reason,
        "last_trip_excerpt": state.last_trip_excerpt,
        "total_trips": state.total_trips,
        "total_net_restarts": state.total_net_restarts,
        "auto_recovery_enabled": True,
        "auto_recovery_eligible_now": (not running) and auto_ok,
        "auto_recovery_status": "container_running" if running else auto_reason,
        "last_auto_recovery_at": fmt_cst(state.last_auto_recovery_at),
        "last_auto_recovery_result": state.last_auto_recovery_result,
        "total_auto_recoveries": state.total_auto_recoveries,
        "last_email_at": fmt_cst(state.last_email_at),
        "last_email_status": state.last_email_status,
        "smtp_ready": smtp_ok,
        "smtp_state": smtp_state,
        "smtp_to": smtp_cfg.get("to_email", DEFAULT_TO_EMAIL),
        "smtp_host": smtp_cfg.get("smtp_host", ""),
        "smtp_port": smtp_cfg.get("smtp_port", ""),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_clear_cooldown() -> int:
    state = load_state()
    state.cooldown_until = 0.0
    save_state(state)
    print(json.dumps({"cleared": True, "now": fmt_cst(time.time())}, ensure_ascii=False))
    return 0


def cmd_test_email() -> int:
    cfg = load_smtp_config()
    ok, status = smtp_configured(cfg)
    if not ok:
        print(
            json.dumps(
                {
                    "ok": False,
                    "status": status,
                    "hint": f"Please set SMTP credentials in {SMTP_CONFIG_PATH} (chmod 0600).",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    now = time.time()
    subject = "【哈基米bot】测试 · NapCat 熔断守护邮件告警连通性测试"
    body = (
        "这是一封来自哈基米 NapCat 守护服务的测试邮件。\n\n"
        f"- 发送时间：{fmt_cst(now)}\n"
        f"- 宿主机名：{socket.gethostname()}\n"
        "- 说明：当检测到 [KickedOffLine]、168 安全受限或连续二维码超时风暴时，"
        "守护服务会自动停止 napcat 容器进入 120/180 分钟冷却，并发送类似邮件通知你人工处理。\n"
    )
    sent, detail = send_alert_email(subject, body, cfg)
    print(json.dumps({"ok": sent, "detail": detail}, ensure_ascii=False, indent=2))
    return 0 if sent else 1


def run_self_test() -> int:
    """Offline self-test including a local loopback mock SMTP server."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        state_path = tmp / "state.json"
        alerts_path = tmp / "alerts.jsonl"

        # 1. Cooldown window tests (day vs night Beijing time)
        day_ts = datetime(2026, 12, 13, 14, 0, 0, tzinfo=CST).timestamp()
        night_ts = datetime(2026, 12, 13, 2, 56, 27, tzinfo=CST).timestamp()
        assert compute_cooldown_seconds(day_ts) == 7200, "day cooldown should be 120m"
        assert compute_cooldown_seconds(night_ts) == 10800, "night cooldown should be 180m"

        # 2. Local loopback mock SMTP server with AUTH PLAIN to test send_alert_email()
        received_mail = {}
        empty_cfg = {
            "enabled": True,
            "smtp_host": "127.0.0.1",
            "smtp_port": 2525,
            "use_ssl": False,
            "use_starttls": False,
            "username": "",
            "password": "",
            "from_email": "hajimi-bot@example.local",
            "to_email": DEFAULT_TO_EMAIL,
        }
        assert smtp_configured(empty_cfg) == (False, "missing_username")

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        mock_port = srv.getsockname()[1]
        srv.listen(1)

        def _mock_smtp_auth():
            conn, _ = srv.accept()
            with conn:
                conn.sendall(b"220 mock-smtp ready\r\n")
                buf = b""
                in_data = False
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    if not in_data:
                        while b"\r\n" in buf:
                            line, buf = buf.split(b"\r\n", 1)
                            cmd = line.decode(errors="replace")
                            upper = cmd.upper()
                            if upper.startswith("EHLO"):
                                conn.sendall(b"250-mock-smtp\r\n250 AUTH PLAIN\r\n")
                            elif upper.startswith("AUTH PLAIN"):
                                received_mail["authed"] = True
                                conn.sendall(b"235 Auth OK\r\n")
                            elif upper.startswith("MAIL FROM:"):
                                received_mail["from"] = cmd
                                conn.sendall(b"250 OK\r\n")
                            elif upper.startswith("RCPT TO:"):
                                received_mail["to"] = cmd
                                conn.sendall(b"250 OK\r\n")
                            elif upper == "DATA":
                                in_data = True
                                conn.sendall(b"354 Send data\r\n")
                                break
                            elif upper == "QUIT":
                                conn.sendall(b"221 Bye\r\n")
                                return
                    if in_data and b"\r\n.\r\n" in buf:
                        body_part, _ = buf.split(b"\r\n.\r\n", 1)
                        received_mail["data"] = body_part.decode(errors="replace")
                        in_data = False
                        conn.sendall(b"250 Queued\r\n")

        smtp_thread = threading.Thread(target=_mock_smtp_auth, daemon=True)
        smtp_thread.start()
        mock_cfg = {
            **empty_cfg,
            "smtp_port": mock_port,
            "username": "alert@example.com",
            "password": "dummy-test-auth",
        }

        # 3. Test KickedOffLine -> QR fallback -> instant circuit-breaker trip + night 180m cooldown + email sent
        fake_now = [night_ts]
        stops = []
        restarts = []

        ctrl = CircuitBreakerController(
            state=GuardianState(),
            state_path=state_path,
            alerts_log_path=alerts_path,
            smtp_config_loader=lambda: mock_cfg,
            stop_fn=lambda: (stops.append(fake_now[0]) or True),
            restart_fn=lambda: (restarts.append(fake_now[0]) or True),
            status_fn=lambda: {"isLogin": False, "isOffline": True, "coreReady": False},
            email_fn=send_alert_email,
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl.process_log_line(
            "12-13 02:56:27 [error] 哈基米 | [KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。"
        ) == "kick_grace_started"
        assert len(stops) == 0
        assert ctrl.process_log_line(
            "12-13 02:56:36 [warn] 请扫描下面的二维码，然后在手Q上授权登录：https://txz.qq.com/p?k=SECRET"
        ) == "tripped_kick_fallback_qr"
        assert len(stops) == 1
        assert ctrl.state.cooldown_until == night_ts + NIGHT_COOLDOWN_SECONDS
        assert ctrl.state.last_email_status == f"sent_to:{DEFAULT_TO_EMAIL}"
        smtp_thread.join(timeout=3)
        srv.close()
        assert received_mail.get("authed") is True
        assert DEFAULT_TO_EMAIL in received_mail.get("to", "")
        assert "SECRET" not in received_mail.get("data", "")

        # 4. Test 168 instant trip (zero grace)
        stops2 = []
        emails2 = []
        fake_now[0] = day_ts
        ctrl2 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state2.json",
            alerts_log_path=tmp / "alerts2.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops2.append(1) or True),
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False},
            email_fn=lambda s, b, c: (emails2.append(s) or (False, "skipped:missing")),
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl2.process_log_line(
            '12-13 08:41:37 [error] [Core] [Login] Login Error , ErrInfo: [1,{"serverErrorCode":168,"message":"你的账号近期存在安全风险"}]'
        ) == "tripped_hard_risk"
        assert len(stops2) == 1
        assert ctrl2.state.cooldown_until == day_ts + DAY_COOLDOWN_SECONDS
        assert len(emails2) == 1

        # 5. Test 3x QR storm trip
        stops3 = []
        ctrl3 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state3.json",
            alerts_log_path=tmp / "alerts3.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops3.append(1) or True),
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False},
            email_fn=lambda s, b, c: (False, "skipped:missing"),
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl3.process_log_line("Login Error,ErrType:  1  ErrCode: 3") == "qr_timeout_1"
        fake_now[0] += 120
        assert ctrl3.process_log_line("Login Error,ErrType:  1  ErrCode: 3") == "qr_timeout_2"
        fake_now[0] += 120
        assert ctrl3.process_log_line("Login Error,ErrType:  1  ErrCode: 3") == "tripped_qr_storm"
        assert len(stops3) == 1

        # 6. Test 1006514 network disconnect bounded restart + 10m rate limit
        restarts4 = []
        stops4 = []
        ctrl4 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state4.json",
            alerts_log_path=tmp / "alerts4.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops4.append(1) or True),
            restart_fn=lambda: (restarts4.append(fake_now[0]) or True),
            status_fn=lambda: {"isLogin": False, "isOffline": True},
            email_fn=lambda s, b, c: (False, "skipped:missing"),
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl4.process_log_line("EventChecker Failed ... 1006514 网络连接异常") == "net_verify_scheduled"
        fake_now[0] += NET_VERIFY_DELAY_SECONDS + 1
        assert ctrl4.tick() == "net_restarted"
        assert len(restarts4) == 1 and len(stops4) == 0
        # Second disconnect 60s later must hit 10m rate limit -> trip breaker instead of looping
        fake_now[0] += 60
        assert ctrl4.process_log_line("EventChecker Failed ... 1006514 网络连接异常") == "net_verify_scheduled"
        fake_now[0] += NET_VERIFY_DELAY_SECONDS + 1
        assert ctrl4.tick() == "tripped_net_rate_limit_10m"
        assert len(restarts4) == 1 and len(stops4) == 1

        # 7. Manual recovery clears cooldown
        ctrl4.record_online_confirmed()
        assert ctrl4.state.cooldown_until == 0.0

        # 8. Post-cooldown auto-recovery for ordinary KickedOffLine -> succeeds on OneBot11 ready
        starts5 = []
        stops5 = []
        emails5 = []
        fake_now[0] = day_ts
        ctrl5 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state5.json",
            alerts_log_path=tmp / "alerts5.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops5.append(fake_now[0]) or True),
            start_fn=lambda: (starts5.append(fake_now[0]) or True),
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False, "isOffline": True, "coreReady": False},
            email_fn=lambda s, b, c: (emails5.append((s, b)) or (True, f"sent_to:{DEFAULT_TO_EMAIL}")),
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl5.process_log_line(
            "12-14 13:17:26 [error] 哈基米 | [KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。"
        ) == "kick_grace_started"
        assert ctrl5.process_log_line(
            "12-14 13:17:37 [info] 没有 -q 指令指定快速登录，将使用二维码登录方式"
        ) == "tripped_kick_fallback_qr"
        assert len(stops5) == 1 and len(emails5) == 1
        # During cooldown: must NOT auto-recover
        fake_now[0] += 600
        assert ctrl5.maybe_auto_recover() == (False, "in_cooldown")
        assert len(starts5) == 0
        # After cooldown expires: starts once
        fake_now[0] = day_ts + DAY_COOLDOWN_SECONDS + 1
        ok_start, since_iso = ctrl5.maybe_auto_recover()
        assert ok_start is True and since_iso.endswith("Z")
        assert len(starts5) == 1
        # Quick login failure line must NOT falsely trip before password fallback runs
        assert ctrl5.process_log_line(
            "12-14 15:17:40 [error] 快速登录错误： 你的用户身份已失效，为保证账号安全，请你重新登录。"
        ) is None
        assert len(stops5) == 1
        # Password fallback succeeds -> online ready
        assert ctrl5.process_log_line("12-14 15:17:42 [info] [AdapterManager] OneBot11 适配器初始化完成") == "online_ready"
        assert ctrl5.state.cooldown_until == 0.0
        assert ctrl5.state.last_auto_recovery_result == "succeeded"

        # 9. Post-cooldown auto-recovery hits captcha (140022008) -> instant trip, email sent, URL redacted, NO second retry
        starts6 = []
        stops6 = []
        emails6 = []
        fake_now[0] = day_ts
        ctrl6 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state6.json",
            alerts_log_path=tmp / "alerts6.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops6.append(fake_now[0]) or True),
            start_fn=lambda: (starts6.append(fake_now[0]) or True),
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False, "isOffline": True, "coreReady": False},
            email_fn=lambda s, b, c: (emails6.append((s, b)) or (True, f"sent_to:{DEFAULT_TO_EMAIL}")),
            clock_fn=lambda: fake_now[0],
        )
        ctrl6.process_log_line("[KickedOffLine] 你的账号当前登录已失效")
        ctrl6.process_log_line("将使用二维码登录方式")
        assert len(stops6) == 1 and len(emails6) == 1
        fake_now[0] = day_ts + DAY_COOLDOWN_SECONDS + 5
        ok_start6, _ = ctrl6.maybe_auto_recover()
        assert ok_start6 is True and len(starts6) == 1
        assert ctrl6.process_log_line(
            "12-14 15:17:45 [warn] 密码回退需要验证码，请在 WebUi 中继续完成验证：https://ssl.captcha.qq.com/cap?sig=TOPSECRET"
        ) == "tripped_auto_password_verify"
        assert len(stops6) == 2 and len(emails6) == 2
        assert "auto_password_login_verify_required" in emails6[-1][0]
        assert "TOPSECRET" not in emails6[-1][1]
        assert ctrl6.state.last_auto_recovery_result == "failed:auto_password_login_verify_required"
        # After SECOND cooldown expires: must NOT auto-recover again
        fake_now[0] = ctrl6.state.cooldown_until + 60
        assert ctrl6.maybe_auto_recover() == (False, "reason_not_auto_recoverable")
        assert len(starts6) == 1

        # 10. Auto-recovery password failure & QR fallback -> instant trip + email
        starts7 = []
        stops7 = []
        emails7 = []
        fake_now[0] = day_ts
        ctrl7 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state7.json",
            alerts_log_path=tmp / "alerts7.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops7.append(fake_now[0]) or True),
            start_fn=lambda: (starts7.append(fake_now[0]) or True),
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False},
            email_fn=lambda s, b, c: (emails7.append((s, b)) or (True, f"sent_to:{DEFAULT_TO_EMAIL}")),
            clock_fn=lambda: fake_now[0],
        )
        ctrl7.process_log_line("[KickedOffLine] 你的账号当前登录已失效")
        ctrl7.process_log_line("将使用二维码登录方式")
        fake_now[0] = day_ts + DAY_COOLDOWN_SECONDS + 5
        assert ctrl7.maybe_auto_recover()[0] is True
        assert ctrl7.process_log_line("12-14 15:17:46 [error] 密码回退登录失败：密码错误") == "tripped_auto_password_failed"
        assert len(stops7) == 2 and len(emails7) == 2

        # 11. 168 hard risk must NEVER auto-recover even after cooldown expires
        starts8 = []
        fake_now[0] = day_ts
        ctrl8 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state8.json",
            alerts_log_path=tmp / "alerts8.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: True,
            start_fn=lambda: (starts8.append(1) or True),
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False},
            email_fn=lambda s, b, c: (False, "skipped:missing"),
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl8.process_log_line('{"serverErrorCode":168,"message":"你的账号近期存在安全风险"}') == "tripped_hard_risk"
        fake_now[0] = ctrl8.state.cooldown_until + 60
        assert ctrl8.maybe_auto_recover() == (False, "reason_not_auto_recoverable")
        assert len(starts8) == 0

        # 12. 24h auto-recovery cap prevents a second auto-recovery within 24h
        fake_now[0] = ctrl5.state.last_auto_recovery_at + 3600
        ctrl5.process_log_line("[KickedOffLine] 你的账号当前登录已失效")
        ctrl5.process_log_line("将使用二维码登录方式")
        fake_now[0] = ctrl5.state.cooldown_until + 10
        assert ctrl5.maybe_auto_recover() == (False, "rate_limit_24h")
        assert len(starts5) == 1

        # 13. Manual start captcha gets 300s WebUI grace, then trips if abandoned
        stops9 = []
        emails9 = []
        fake_now[0] = day_ts
        ctrl9 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state9.json",
            alerts_log_path=tmp / "alerts9.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops9.append(1) or True),
            start_fn=lambda: True,
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False, "coreReady": False, "loginError": "密码回退需要验证码"},
            email_fn=lambda s, b, c: (emails9.append(s) or (True, f"sent_to:{DEFAULT_TO_EMAIL}")),
            clock_fn=lambda: fake_now[0],
        )
        assert ctrl9.process_log_line("12-14 19:00:01 [warn] 密码回退需要验证码，请在 WebUi 中继续完成验证") == "manual_verify_grace_started"
        assert len(stops9) == 0
        fake_now[0] += MANUAL_VERIFY_GRACE_SECONDS + 1
        assert ctrl9.tick() == "tripped_manual_verify_timeout"
        assert len(stops9) == 1 and len(emails9) == 1

        # 14. Auto-recovery timeout (90s without coming online) -> trip + stop + email
        stops10 = []
        emails10 = []
        fake_now[0] = day_ts
        ctrl10 = CircuitBreakerController(
            state=GuardianState(),
            state_path=tmp / "state10.json",
            alerts_log_path=tmp / "alerts10.jsonl",
            smtp_config_loader=lambda: {},
            stop_fn=lambda: (stops10.append(1) or True),
            start_fn=lambda: True,
            restart_fn=lambda: True,
            status_fn=lambda: {"isLogin": False, "coreReady": False, "loginError": ""},
            email_fn=lambda s, b, c: (emails10.append(s) or (True, f"sent_to:{DEFAULT_TO_EMAIL}")),
            clock_fn=lambda: fake_now[0],
        )
        ctrl10.process_log_line("[KickedOffLine] 你的账号当前登录已失效")
        ctrl10.process_log_line("将使用二维码登录方式")
        fake_now[0] = day_ts + DAY_COOLDOWN_SECONDS + 5
        assert ctrl10.maybe_auto_recover()[0] is True
        fake_now[0] += AUTO_RECOVERY_TIMEOUT_SECONDS + 1
        assert ctrl10.tick() == "tripped_auto_password_timeout"
        assert len(stops10) == 2 and len(emails10) == 2

    print(
        json.dumps(
            {
                "self_test": "PASS",
                "checks": [
                    "day_120m_and_night_180m_cooldown",
                    "mock_smtp_auth_and_redaction",
                    "kicked_offline_grace_and_qr_fallback_trip",
                    "server_error_168_instant_trip",
                    "qr_3x_storm_trip",
                    "net_1006514_bounded_restart_and_10m_rate_limit",
                    "manual_online_clears_cooldown",
                    "post_cooldown_auto_password_recovery_success",
                    "auto_password_captcha_instant_trip_email_and_no_second_retry",
                    "auto_password_fail_instant_trip_and_email",
                    "hard_risk_168_never_auto_recovers",
                    "auto_recovery_24h_rate_limit",
                    "manual_start_verify_grace_and_timeout_trip",
                    "auto_recovery_90s_timeout_trip",
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Hajimi NapCat circuit-breaker guardian")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run", action="store_true", help="Run guardian daemon")
    group.add_argument("--status", action="store_true", help="Print guardian status JSON")
    group.add_argument("--clear-cooldown", action="store_true", help="Clear cooldown lock")
    group.add_argument("--test-email", action="store_true", help="Send a test alert email")
    group.add_argument("--self-test", action="store_true", help="Run offline unit tests")
    args = parser.parse_args()

    if args.run:
        return run_daemon()
    if args.status:
        return cmd_status()
    if args.clear_cooldown:
        return cmd_clear_cooldown()
    if args.test_email:
        return cmd_test_email()
    if args.self_test:
        return run_self_test()
    return 1


if __name__ == "__main__":
    sys.exit(main())
