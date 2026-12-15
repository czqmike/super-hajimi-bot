from __future__ import annotations

from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star

from .pacing import (
    PacingConfig,
    QQPacingController,
    install_aiocqhttp_hook,
    uninstall_aiocqhttp_hook,
)


class QQPacingPlugin(Star):
    """Add gentle 0.5-2.0s reply delay and anti-burst spacing on aiocqhttp."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        cfg = PacingConfig.from_mapping(dict(self.config) if self.config else {})
        self.controller = QQPacingController(cfg)
        self._target_cls = None
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                AiocqhttpMessageEvent,
            )

            self._target_cls = AiocqhttpMessageEvent
            install_aiocqhttp_hook(AiocqhttpMessageEvent, self.controller)
            logger.info(
                "QQ pacing hook installed: enabled=%s reply=%.2f-%.2fs gap=%.2f-%.2fs",
                cfg.enabled,
                cfg.min_reply_delay_sec,
                cfg.max_reply_delay_sec,
                cfg.min_send_gap_sec,
                cfg.max_send_gap_sec,
            )
        except Exception as exc:
            logger.warning("Failed to install QQ pacing hook: %s", exc)

    async def terminate(self):
        if self._target_cls is not None:
            try:
                uninstall_aiocqhttp_hook(self._target_cls)
                logger.info("QQ pacing hook uninstalled cleanly.")
            except Exception as exc:
                logger.warning("Failed to uninstall QQ pacing hook: %s", exc)
