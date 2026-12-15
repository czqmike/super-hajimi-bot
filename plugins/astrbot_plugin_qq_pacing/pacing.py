from __future__ import annotations

import asyncio
import dataclasses
import random
import time
from typing import Any, Callable


@dataclasses.dataclass
class PacingConfig:
    enabled: bool = True
    min_reply_delay_sec: float = 0.5
    max_reply_delay_sec: float = 2.0
    min_send_gap_sec: float = 0.8
    max_send_gap_sec: float = 2.0

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "PacingConfig":
        raw = raw or {}
        enabled = bool(raw.get("enabled", True))
        min_r = max(0.0, float(raw.get("min_reply_delay_sec", 0.5)))
        max_r = max(min_r, float(raw.get("max_reply_delay_sec", 2.0)))
        min_g = max(0.0, float(raw.get("min_send_gap_sec", 0.8)))
        max_g = max(min_g, float(raw.get("max_send_gap_sec", 2.0)))
        return cls(
            enabled=enabled,
            min_reply_delay_sec=min_r,
            max_reply_delay_sec=max_r,
            min_send_gap_sec=min_g,
            max_send_gap_sec=max_g,
        )


def extract_event_timestamp(event: Any) -> float | None:
    if event is None:
        return None
    raw_ts = None
    if isinstance(event, dict):
        raw_ts = event.get("time")
    else:
        raw_ts = getattr(event, "time", None)
    if raw_ts is None:
        return None
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return ts


class QQPacingController:
    """Apply bounded reply delay and consecutive send spacing for QQ."""

    def __init__(
        self,
        config: PacingConfig,
        uniform_fn: Callable[[float, float], float] = random.uniform,
        wall_clock_fn: Callable[[], float] = time.time,
        mono_clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.uniform_fn = uniform_fn
        self.wall_clock_fn = wall_clock_fn
        self.mono_clock_fn = mono_clock_fn
        self.sleep_fn = sleep_fn
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_send_mono: float | None = None

    def update_config(self, config: PacingConfig) -> None:
        self.config = config

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        lock = self._locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop_id] = lock
        return lock

    def compute_reply_wait(self, event: Any) -> float:
        cfg = self.config
        if not cfg.enabled or cfg.max_reply_delay_sec <= 0:
            return 0.0
        event_ts = extract_event_timestamp(event)
        if event_ts is None:
            return 0.0
        target = self.uniform_fn(cfg.min_reply_delay_sec, cfg.max_reply_delay_sec)
        elapsed = self.wall_clock_fn() - event_ts
        if elapsed < 0:
            # Handle minor clock skew without stalling beyond target
            elapsed = 0.0
        remaining = target - elapsed
        if remaining <= 0:
            return 0.0
        return min(remaining, cfg.max_reply_delay_sec)

    async def pace(self, event: Any = None) -> float:
        cfg = self.config
        if not cfg.enabled:
            return 0.0

        total_slept = 0.0
        reply_wait = self.compute_reply_wait(event)
        if reply_wait > 0:
            await self.sleep_fn(reply_wait)
            total_slept += reply_wait

        async with self._get_lock():
            now_mono = self.mono_clock_fn()
            if self._last_send_mono is not None and cfg.max_send_gap_sec > 0:
                target_gap = self.uniform_fn(cfg.min_send_gap_sec, cfg.max_send_gap_sec)
                elapsed_gap = max(0.0, now_mono - self._last_send_mono)
                gap_wait = target_gap - elapsed_gap
                if gap_wait > 0:
                    await self.sleep_fn(gap_wait)
                    total_slept += gap_wait
            self._last_send_mono = self.mono_clock_fn()

        return total_slept


_HOOK_ATTR = "_hajimi_qq_pacing_orig_send_message"


def install_aiocqhttp_hook(target_cls: Any, controller: QQPacingController) -> None:
    if _HOOK_ATTR not in target_cls.__dict__:
        setattr(target_cls, _HOOK_ATTR, (target_cls.__dict__["send_message"],))

    (orig_descriptor,) = target_cls.__dict__[_HOOK_ATTR]

    @classmethod
    async def paced_send_message(
        cls,
        bot,
        message_chain,
        event=None,
        is_group: bool = False,
        session_id: str | None = None,
    ):
        try:
            await controller.pace(event=event)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never block outbound message delivery on pacing errors
            pass
        bound_orig = orig_descriptor.__get__(None, cls)
        return await bound_orig(
            bot=bot,
            message_chain=message_chain,
            event=event,
            is_group=is_group,
            session_id=session_id,
        )

    target_cls.send_message = paced_send_message


def uninstall_aiocqhttp_hook(target_cls: Any) -> None:
    if _HOOK_ATTR in target_cls.__dict__:
        (orig_descriptor,) = target_cls.__dict__[_HOOK_ATTR]
        target_cls.send_message = orig_descriptor
        delattr(target_cls, _HOOK_ATTR)
