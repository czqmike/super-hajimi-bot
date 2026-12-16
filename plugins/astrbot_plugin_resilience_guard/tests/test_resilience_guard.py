from __future__ import annotations

import asyncio
import base64
import copy
import sys
import types
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from config import GuardConfig  # noqa: E402
from provider_guards import (  # noqa: E402
    inject_web_search_tool,
    install_gemini_guards,
    install_xai_web_search_guard,
    is_gemini_signature_400_error,
    is_valid_gemini_thought_signature,
    is_xai_responses_provider,
    sanitize_gemini_payloads,
    uninstall_gemini_guards,
    uninstall_xai_web_search_guard,
)
from turn_monitor import (  # noqa: E402
    TurnMonitor,
    install_runner_fallback_hook,
    response_has_content,
    uninstall_runner_fallback_hook,
)


class _FakeEvent:
    def __init__(self, platform: str = "aiocqhttp", extras: dict | None = None):
        self._platform = platform
        self._extras = dict(extras or {})

    def get_platform_name(self) -> str:
        return self._platform

    def get_extra(self, key: str):
        return self._extras.get(key)

    def set_extra(self, key: str, value):
        self._extras[key] = value


class _FakeResponse:
    def __init__(self, role: str = "assistant", completion_text: str = "", chain=None):
        self.role = role
        self.completion_text = completion_text
        self.result_chain = types.SimpleNamespace(chain=chain) if chain is not None else None


class ProviderGuardsTests(unittest.IsolatedAsyncioTestCase):
    def test_valid_and_invalid_gemini_thought_signatures(self) -> None:
        valid_std = base64.b64encode(b"\x12\x34\x56\x78" * 16).decode("utf-8")
        valid_urlsafe = base64.urlsafe_b64encode(b"\xff\xfe\xfd\xfc" * 12).decode("utf-8")
        self.assertTrue(is_valid_gemini_thought_signature(valid_std))
        self.assertTrue(is_valid_gemini_thought_signature(valid_urlsafe))

        # Foreign OpenAI Responses JSON with Chinese text
        foreign_cn = (
            '{"type": "openai_responses_reasoning", "items": [{"id": "rs_1", '
            '"summary": [{"text": "哈基米查麦当劳"}]}]}'
        )
        # Foreign OpenAI Responses JSON with ASCII only (traps non-validating b64decode)
        foreign_ascii = (
            '{"type": "openai_responses_reasoning", "items": [{"id": "rs_7d38", '
            '"summary": [], "type": "reasoning", "encrypted_content": "uDzTX0w/Kgs=", '
            '"status": "completed"}]}'
        )
        self.assertFalse(is_valid_gemini_thought_signature(foreign_cn))
        self.assertFalse(is_valid_gemini_thought_signature(foreign_ascii))
        self.assertFalse(is_valid_gemini_thought_signature(""))
        self.assertFalse(is_valid_gemini_thought_signature("short"))
        self.assertFalse(is_valid_gemini_thought_signature(None))

    def test_sanitize_gemini_payloads_non_mutating(self) -> None:
        valid_sig = base64.b64encode(b"gemini-valid-signature-bytes").decode("utf-8")
        foreign_ascii = '{"type": "openai_responses_reasoning", "items": [{"summary": []}]}'
        payloads = {
            "messages": [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "think", "think": "x", "encrypted": foreign_ascii},
                        {"type": "text", "text": "hello"},
                    ],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "think", "think": "", "encrypted": valid_sig}],
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": "c1",
                            "function": {"name": "save_long_term_memory", "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    "thought_signature": valid_sig,
                                    "server_parts": [
                                        {
                                            "thought_signature": valid_sig,
                                            "tool_call": {"tool_type": "GOOGLE_SEARCH_WEB"},
                                        }
                                    ],
                                }
                            },
                        }
                    ],
                },
            ]
        }
        original_snapshot = copy.deepcopy(payloads)

        # Normal mode: strips foreign think signature, keeps valid Gemini signature & server_parts
        sanitized, stats = sanitize_gemini_payloads(payloads, strip_server_parts=False)
        self.assertEqual(payloads, original_snapshot)
        self.assertEqual(stats["stripped_think_sigs"], 1)
        self.assertEqual(stats["stripped_server_parts"], 0)
        self.assertIsNone(sanitized["messages"][1]["content"][0]["encrypted"])
        self.assertEqual(sanitized["messages"][2]["content"][0]["encrypted"], valid_sig)
        self.assertIn(
            "server_parts",
            sanitized["messages"][2]["tool_calls"][0]["extra_content"]["google"],
        )

        # Retry mode: strips server_parts while preserving valid tool thought_signature
        sanitized2, stats2 = sanitize_gemini_payloads(payloads, strip_server_parts=True)
        self.assertEqual(stats2["stripped_server_parts"], 1)
        g_extra = sanitized2["messages"][2]["tool_calls"][0]["extra_content"]["google"]
        self.assertNotIn("server_parts", g_extra)
        self.assertEqual(g_extra["thought_signature"], valid_sig)

    async def test_gemini_query_retries_once_on_thought_signature_400(self) -> None:
        valid_sig = base64.b64encode(b"gemini-valid-signature-bytes").decode("utf-8")
        seen_has_server_parts: list[bool] = []

        class _FakeGemini:
            async def _prepare_conversation(self, payloads):
                tc = payloads["messages"][0]["tool_calls"][0]
                has_sp = "server_parts" in tc["extra_content"]["google"]
                seen_has_server_parts.append(has_sp)
                return has_sp

            async def _query(self, payloads, tools, **kwargs):
                has_sp = await self._prepare_conversation(payloads)
                if has_sp:
                    raise RuntimeError(
                        "400 INVALID_ARGUMENT. Function call is missing a thought_signature "
                        "in functionCall parts. Additional data, function call `google:search` , position 16."
                    )
                return _FakeResponse(completion_text="ok-after-strip")

            async def _query_stream(self, payloads, tools, **kwargs):
                has_sp = await self._prepare_conversation(payloads)
                if has_sp:
                    raise RuntimeError("400 INVALID_ARGUMENT: Corrupted thought signature.")
                yield _FakeResponse(completion_text="stream-ok")

        cfg = GuardConfig()
        install_gemini_guards(_FakeGemini, cfg)
        try:
            inst = _FakeGemini()
            payload = {
                "messages": [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "function": {"name": "fn", "arguments": "{}"},
                                "extra_content": {
                                    "google": {
                                        "thought_signature": valid_sig,
                                        "server_parts": [
                                            {"thought_signature": valid_sig, "tool_call": {"id": "s1"}}
                                        ],
                                    }
                                },
                            }
                        ],
                    }
                ]
            }
            resp = await inst._query(payload, tools=None)
            self.assertEqual(resp.completion_text, "ok-after-strip")
            self.assertEqual(seen_has_server_parts, [True, False])

            # Streaming retry also works before first chunk
            seen_has_server_parts.clear()
            chunks = [c async for c in inst._query_stream(payload, tools=None)]
            self.assertEqual([c.completion_text for c in chunks], ["stream-ok"])
            self.assertEqual(seen_has_server_parts, [True, False])
        finally:
            uninstall_gemini_guards(_FakeGemini)
            self.assertFalse(getattr(_FakeGemini, "_rg_gemini_installed", False))

    async def test_xai_web_search_injection_only_for_xai_with_tools(self) -> None:
        captured_tools: list[list | None] = []

        class _FakeResponsesRes:
            async def create(self, **kwargs):
                captured_tools.append(kwargs.get("tools"))
                return _FakeResponse(completion_text="ok")

        class _FakeResponsesProvider:
            def __init__(self, prov_cfg):
                self.provider_config = prov_cfg
                self.client = types.SimpleNamespace(responses=_FakeResponsesRes())

            async def _query(self, payloads, tools, **kwargs):
                req_tools = [{"type": "function", "name": "demo"}] if tools else None
                call_kwargs = {"model": "grok-4.7"}
                if req_tools is not None:
                    call_kwargs["tools"] = req_tools
                return await self.client.responses.create(**call_kwargs)

        cfg = GuardConfig()
        install_xai_web_search_guard(_FakeResponsesProvider, cfg)
        try:
            xai_prov = _FakeResponsesProvider(
                {"id": "xai/grok-4.7", "provider": "xai", "api_base": "https://api.x.ai/v1"}
            )
            openai_prov = _FakeResponsesProvider(
                {"id": "openai/gpt-5", "provider": "openai", "api_base": "https://api.openai.com/v1"}
            )
            fake_toolset = types.SimpleNamespace(openai_schema=lambda: [{"function": {"name": "demo"}}])

            # 1. xAI with tools -> injects web_search
            await xai_prov._query({}, fake_toolset)
            # 2. xAI without tools (e.g. compression) -> does NOT inject web_search
            await xai_prov._query({}, None)
            # 3. Non-xAI with tools -> does NOT inject web_search
            await openai_prov._query({}, fake_toolset)

            self.assertEqual(
                captured_tools[0],
                [{"type": "function", "name": "demo"}, {"type": "web_search"}],
            )
            self.assertIsNone(captured_tools[1])
            self.assertEqual(captured_tools[2], [{"type": "function", "name": "demo"}])
            self.assertTrue(is_xai_responses_provider(xai_prov))
            self.assertFalse(is_xai_responses_provider(openai_prov))
            self.assertEqual(
                len(inject_web_search_tool([{"type": "web_search"}])),
                1,
            )
        finally:
            uninstall_xai_web_search_guard(_FakeResponsesProvider)

    def test_error_classifier(self) -> None:
        self.assertTrue(
            is_gemini_signature_400_error(
                RuntimeError("400 INVALID_ARGUMENT: Corrupted thought signature.")
            )
        )
        self.assertFalse(
            is_gemini_signature_400_error(RuntimeError("503 UNAVAILABLE: high demand"))
        )


class TurnMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_fast_turn_sends_no_slow_notice(self) -> None:
        sent: list[str] = []
        cfg = GuardConfig(slow_notice_delay_sec=0.2)
        monitor = TurnMonitor(cfg)
        event = _FakeEvent()

        async def send_fn(_ev, text: str) -> None:
            sent.append(text)

        monitor.begin_turn(
            event,
            send_fn=send_fn,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            has_existing_custom_error=False,
        )
        await asyncio.sleep(0.02)
        outcome = await monitor.finish_turn(
            event,
            end_reason="completed",
            response=_FakeResponse(completion_text="707 大卡"),
            has_existing_custom_error=True,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            send_fn=send_fn,
        )
        await asyncio.sleep(0.25)
        self.assertEqual(outcome, "ok")
        self.assertEqual(sent, [])

    async def test_slow_turn_and_fallback_notice_sent_once(self) -> None:
        sent: list[str] = []
        cfg = GuardConfig(slow_notice_delay_sec=0.05)
        monitor = TurnMonitor(cfg)
        event = _FakeEvent()

        async def send_fn(_ev, text: str) -> None:
            sent.append(text)

        monitor.begin_turn(event, send_fn=send_fn)
        monitor.mark_fallback_switched(event, "xai/grok-4.7")
        await asyncio.sleep(0.09)
        await monitor.finish_turn(
            event,
            end_reason="completed",
            response=_FakeResponse(completion_text="done"),
            has_existing_custom_error=True,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            send_fn=send_fn,
        )
        self.assertEqual(sent, [cfg.fallback_notice_text])

    async def test_runner_fallback_hook_marks_switch(self) -> None:
        cfg = GuardConfig(slow_notice_delay_sec=0.05)
        monitor = TurnMonitor(cfg)
        event = _FakeEvent()
        sent: list[str] = []

        class _FakeRunner:
            def __init__(self):
                self.run_context = types.SimpleNamespace(
                    context=types.SimpleNamespace(event=event)
                )
                self.provider = types.SimpleNamespace(provider_config={"id": "xai/grok-4.7"})

            async def _iter_llm_responses(self, include_model: bool = True):
                yield _FakeResponse(completion_text="fallback-answer")

        install_runner_fallback_hook(_FakeRunner, monitor)
        try:
            monitor.begin_turn(event, send_fn=lambda _e, t: asyncio.sleep(0, sent.append(t)))
            runner = _FakeRunner()
            _ = [r async for r in runner._iter_llm_responses(include_model=False)]
            self.assertEqual(monitor.get_state(event).switched_to_provider_id, "xai/grok-4.7")
        finally:
            monitor.cancel_all()
            uninstall_runner_fallback_hook(_FakeRunner)

    async def test_terminal_backups_no_duplicates(self) -> None:
        cfg = GuardConfig(slow_notice_delay_sec=10.0)
        monitor = TurnMonitor(cfg)
        sent: list[str] = []

        async def send_fn(_ev, text: str) -> None:
            sent.append(text)

        # 1. Failed turn without existing custom error -> sets persona_custom_error_message, no direct send
        ev_err = _FakeEvent()
        monitor.begin_turn(ev_err, send_fn=send_fn)
        res = await monitor.finish_turn(
            ev_err,
            end_reason="error",
            response=_FakeResponse(role="err", completion_text="All chat models failed"),
            has_existing_custom_error=False,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            send_fn=send_fn,
        )
        self.assertEqual(res, "set_error_backup")
        self.assertEqual(ev_err.get_extra("persona_custom_error_message"), cfg.error_backup_text)
        self.assertEqual(sent, [])

        # 2. Max steps with empty reply -> sends max_steps backup once
        ev_max = _FakeEvent()
        monitor.begin_turn(ev_max, send_fn=send_fn)
        res = await monitor.finish_turn(
            ev_max,
            end_reason="max_steps",
            response=_FakeResponse(role="assistant", completion_text=""),
            has_existing_custom_error=True,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            send_fn=send_fn,
        )
        self.assertEqual(res, "sent_max_steps_backup")
        self.assertEqual(sent, [cfg.max_steps_backup_text])

        # 3. Completed with media-only chain (e.g. voice Record) -> NOT empty, no backup sent
        ev_media = _FakeEvent()
        monitor.begin_turn(ev_media, send_fn=send_fn)
        media_resp = _FakeResponse(
            role="assistant", completion_text="", chain=[types.SimpleNamespace(file="a.silk")]
        )
        self.assertTrue(response_has_content(media_resp))
        res = await monitor.finish_turn(
            ev_media,
            end_reason="completed",
            response=media_resp,
            has_existing_custom_error=True,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            send_fn=send_fn,
        )
        self.assertEqual(res, "ok")
        self.assertEqual(len(sent), 1)

        # 4. Cancelled turn (/stop) -> no backup sent
        ev_cancel = _FakeEvent()
        monitor.begin_turn(ev_cancel, send_fn=send_fn)
        res = await monitor.finish_turn(
            ev_cancel,
            end_reason="cancelled",
            response=None,
            has_existing_custom_error=True,
            set_custom_error_fn=lambda ev, msg: ev.set_extra("persona_custom_error_message", msg),
            send_fn=send_fn,
        )
        self.assertEqual(res, "cancelled")
        self.assertEqual(len(sent), 1)

        # 5. Webchat skipped
        ev_web = _FakeEvent(platform="webchat")
        self.assertIsNone(monitor.begin_turn(ev_web, send_fn=send_fn))


if __name__ == "__main__":
    unittest.main()
