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

from commands import (  # noqa: E402
    HELP_MENU,
    extract_mentioned_ids,
    handle_safe_mode_command,
)
from config import GuardConfig  # noqa: E402
from provider_guards import (  # noqa: E402
    inject_web_search_tool,
    inject_xai_search_tools,
    install_context_compression_guard,
    install_gemini_guards,
    install_xai_web_search_guard,
    is_gemini_signature_400_error,
    is_valid_gemini_thought_signature,
    is_xai_responses_provider,
    reset_agent_turn_context,
    sanitize_gemini_payloads,
    sanitize_xai_responses_input,
    set_agent_turn_context,
    truncate_rounds_for_failed_compression,
    uninstall_context_compression_guard,
    uninstall_gemini_guards,
    uninstall_xai_web_search_guard,
)
from safety_bypass import (  # noqa: E402
    install_content_safety_bypass_guard,
    is_safety_bypass_event,
    relax_safe_mode_prompt,
    strip_safety_instructions,
    uninstall_content_safety_bypass_guard,
)
from turn_monitor import (  # noqa: E402
    TurnMonitor,
    install_runner_fallback_hook,
    response_has_content,
    uninstall_runner_fallback_hook,
)


class _FakeEvent:
    def __init__(
        self,
        platform: str = "aiocqhttp",
        extras: dict | None = None,
        *,
        sender_id: str = "20001",
        role: str = "member",
        private: bool = True,
    ):
        self._platform = platform
        self._extras = dict(extras or {})
        self._sender_id = sender_id
        self.role = role
        self._private = private
        self.stopped = False

    def get_platform_name(self) -> str:
        return self._platform

    def get_sender_id(self) -> str:
        return self._sender_id

    def is_admin(self) -> bool:
        return self.role == "admin"

    def is_private_chat(self) -> bool:
        return self._private

    def stop_event(self) -> None:
        self.stopped = True

    def get_extra(self, key: str):
        return self._extras.get(key)

    def set_extra(self, key: str, value):
        self._extras[key] = value


class _FakeResponse:
    def __init__(
        self,
        role: str = "assistant",
        completion_text: str = "",
        chain=None,
        usage=None,
    ):
        self.role = role
        self.completion_text = completion_text
        self.result_chain = types.SimpleNamespace(chain=chain) if chain is not None else None
        self.usage = usage


class _FakeSafetySetting:
    def __init__(self, category: str, threshold: str):
        self.category = category
        self.threshold = threshold


class _FakeGenConfig:
    def __init__(self, safety_settings: list[_FakeSafetySetting]):
        self.safety_settings = safety_settings

    def model_copy(self, *, update: dict | None = None):
        copied = _FakeGenConfig(list(self.safety_settings))
        if update and "safety_settings" in update:
            copied.safety_settings = update["safety_settings"]
        return copied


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
                                            "thought_signature": None,
                                            "tool_call": {"id": "s1", "name": "google:search"},
                                        }
                                    ],
                                }
                            },
                        },
                        {
                            "type": "function",
                            "id": "c2",
                            "function": {"name": "other", "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    "thought_signature": foreign_ascii,
                                }
                            },
                        },
                    ],
                },
            ]
        }
        snapshot = copy.deepcopy(payloads)

        cleaned, stats = sanitize_gemini_payloads(payloads, strip_server_parts=False)
        self.assertEqual(payloads, snapshot)  # original untouched
        self.assertEqual(stats["stripped_think_sigs"], 1)
        self.assertEqual(stats["stripped_tool_sigs"], 1)
        self.assertEqual(stats["stripped_server_parts"], 1)

        self.assertIsNone(cleaned["messages"][1]["content"][0]["encrypted"])
        self.assertEqual(cleaned["messages"][2]["content"][0]["encrypted"], valid_sig)
        self.assertNotIn("server_parts", cleaned["messages"][2]["tool_calls"][0]["extra_content"]["google"])
        self.assertEqual(
            cleaned["messages"][2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"],
            valid_sig,
        )
        self.assertNotIn(
            "thought_signature", cleaned["messages"][2]["tool_calls"][1]["extra_content"]["google"]
        )

    async def test_gemini_retry_strips_server_parts_on_400(self) -> None:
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

    async def test_gemini_safety_relaxed_only_for_whitelisted_context(self) -> None:
        class _FakeGeminiSafety:
            CATEGORY_MAPPING = {
                "harassment": "HARM_HARASSMENT",
                "hate_speech": "HARM_HATE",
                "sexually_explicit": "HARM_SEX",
                "dangerous_content": "HARM_DANGEROUS",
            }
            THRESHOLD_MAPPING = {
                "BLOCK_NONE": "BLOCK_NONE",
                "BLOCK_MEDIUM_AND_ABOVE": "BLOCK_MEDIUM_AND_ABOVE",
            }

            def __init__(self):
                self.safety_settings = [
                    _FakeSafetySetting("HARM_HARASSMENT", "BLOCK_MEDIUM_AND_ABOVE"),
                    _FakeSafetySetting("HARM_DANGEROUS", "BLOCK_MEDIUM_AND_ABOVE"),
                ]

            async def _prepare_conversation(self, payloads):
                return payloads

            async def _prepare_query_config(self, *args, **kwargs):
                return _FakeGenConfig(self.safety_settings)

            async def _query(self, payloads, tools, **kwargs):
                return await self._prepare_query_config()

        cfg = GuardConfig()
        install_gemini_guards(_FakeGeminiSafety, cfg)
        try:
            inst = _FakeGeminiSafety()

            # Non-whitelisted default keeps BLOCK_MEDIUM_AND_ABOVE
            normal_cfg = await inst._prepare_query_config()
            self.assertEqual(
                [s.threshold for s in normal_cfg.safety_settings],
                ["BLOCK_MEDIUM_AND_ABOVE", "BLOCK_MEDIUM_AND_ABOVE"],
            )

            # Whitelisted admin context relaxes to BLOCK_NONE across all 4 categories
            tokens = set_agent_turn_context(in_agent_turn=True, gemini_safety_bypass=True)
            try:
                admin_cfg = await inst._prepare_query_config()
            finally:
                reset_agent_turn_context(tokens)

            self.assertEqual(len(admin_cfg.safety_settings), 4)
            self.assertTrue(all(s.threshold == "BLOCK_NONE" for s in admin_cfg.safety_settings))

            # Instance default remains untouched for subsequent non-admin requests
            after_cfg = await inst._prepare_query_config()
            self.assertEqual(
                [s.threshold for s in after_cfg.safety_settings],
                ["BLOCK_MEDIUM_AND_ABOVE", "BLOCK_MEDIUM_AND_ABOVE"],
            )
        finally:
            uninstall_gemini_guards(_FakeGeminiSafety)

    async def test_xai_search_injection_web_and_x_and_agent_turn(self) -> None:
        captured_tools: list[list | None] = []

        class _FakeResponsesRes:
            async def create(self, **kwargs):
                captured_tools.append(kwargs.get("tools"))
                usage = types.SimpleNamespace(
                    server_side_tool_usage_details={"web_search_calls": 1, "x_search_calls": 1}
                )
                return _FakeResponse(completion_text="ok", usage=usage)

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

            # 1. xAI with tools -> injects web_search + x_search
            await xai_prov._query({}, fake_toolset)
            # 2. xAI without tools outside agent turn (e.g. compression) -> does NOT inject
            await xai_prov._query({}, None)
            # 3. xAI without tools INSIDE agent turn -> injects web_search + x_search
            tokens = set_agent_turn_context(in_agent_turn=True, gemini_safety_bypass=False)
            try:
                await xai_prov._query({}, None)
            finally:
                reset_agent_turn_context(tokens)
            # 4. Non-xAI with tools -> does NOT inject
            await openai_prov._query({}, fake_toolset)

            self.assertEqual(
                captured_tools[0],
                [
                    {"type": "function", "name": "demo"},
                    {"type": "web_search"},
                    {"type": "x_search"},
                ],
            )
            self.assertIsNone(captured_tools[1])
            self.assertEqual(
                captured_tools[2],
                [{"type": "web_search"}, {"type": "x_search"}],
            )
            self.assertEqual(captured_tools[3], [{"type": "function", "name": "demo"}])
            self.assertTrue(is_xai_responses_provider(xai_prov))
            self.assertFalse(is_xai_responses_provider(openai_prov))
            self.assertEqual(
                len(inject_web_search_tool([{"type": "web_search"}])),
                1,
            )
            self.assertEqual(
                inject_xai_search_tools(
                    [{"type": "web_search"}, {"type": "x_search"}],
                    enable_web_search=True,
                    enable_x_search=True,
                ),
                [{"type": "web_search"}, {"type": "x_search"}],
            )
            self.assertEqual(
                inject_xai_search_tools(
                    [{"type": "function", "name": "demo"}],
                    enable_web_search=True,
                    enable_x_search=False,
                ),
                [{"type": "function", "name": "demo"}, {"type": "web_search"}],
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


class SafetyBypassTests(unittest.IsolatedAsyncioTestCase):
    def test_whitelist_and_admin_matching(self) -> None:
        cfg = GuardConfig.from_mapping(
            {
                "admin_safety_bypass": True,
                "safety_bypass_whitelist": ["30003", " 40004 "],
            }
        )
        admin_ev = _FakeEvent(sender_id="10001", role="admin")
        member_ev = _FakeEvent(sender_id="20002", role="member")
        wl_ev = _FakeEvent(sender_id="30003", role="member")
        admin_by_id_ev = _FakeEvent(sender_id="50005", role="member")

        self.assertTrue(is_safety_bypass_event(admin_ev, cfg))
        self.assertFalse(is_safety_bypass_event(member_ev, cfg))
        self.assertTrue(is_safety_bypass_event(wl_ev, cfg))
        self.assertTrue(is_safety_bypass_event(admin_by_id_ev, cfg, admin_ids=("50005",)))

        # Disable admin bypass -> only explicit whitelist passes
        cfg_no_admin = GuardConfig.from_mapping(
            {
                "admin_safety_bypass": False,
                "safety_bypass_whitelist": "30003,40004",
            }
        )
        self.assertFalse(is_safety_bypass_event(admin_ev, cfg_no_admin, admin_ids=("10001",)))
        self.assertTrue(is_safety_bypass_event(wl_ev, cfg_no_admin))

        # Master disabled -> nobody passes
        cfg_off = GuardConfig(enabled=False, admin_safety_bypass=True)
        self.assertFalse(is_safety_bypass_event(admin_ev, cfg_off))

    def test_strip_safety_instructions(self) -> None:
        prompt = (
            "<safety_instructions>\n"
            "You are running in Safe Mode.\n\n"
            "Follow these rules:\n"
            "- Avoid sexual, violent, extremist, hateful, illegal, or harmful content.\n"
            "</safety_instructions>\n\n\n"
            "<persona_instructions>\n你是哈基米。\n</persona_instructions>\n"
        )
        cleaned, removed = strip_safety_instructions(prompt)
        self.assertTrue(removed)
        self.assertNotIn("Safe Mode", cleaned)
        self.assertNotIn("<safety_instructions>", cleaned)
        self.assertIn("<persona_instructions>", cleaned)
        self.assertIn("你是哈基米。", cleaned)

        plain = "<persona_instructions>\n你是哈基米。\n</persona_instructions>"
        cleaned2, removed2 = strip_safety_instructions(plain)
        self.assertFalse(removed2)
        self.assertEqual(cleaned2, plain)

    def test_relax_safe_mode_prompt_removes_only_sexual_inside_safety_tag(self) -> None:
        prompt = (
            "<safety_instructions>\n"
            "You are running in Safe Mode.\n\n"
            "Follow these rules:\n"
            "- Avoid sexual, violent, extremist, hateful, illegal, or harmful content.\n"
            "- Do NOT comment on or take positions on real-world political and sensitive controversial topics.\n"
            "</safety_instructions>\n\n"
            "<persona_instructions>\n"
            "- Avoid sexual, foo outside tag should stay untouched.\n"
            "</persona_instructions>\n"
        )
        updated, changed = relax_safe_mode_prompt(prompt, remove_sexual=True)
        self.assertTrue(changed)
        self.assertIn(
            "- Avoid violent, extremist, hateful, illegal, or harmful content.",
            updated,
        )
        self.assertNotIn("Avoid sexual, violent", updated)
        self.assertIn(
            "Do NOT comment on or take positions on real-world political",
            updated,
        )
        # Outside <safety_instructions> must remain untouched
        self.assertIn("- Avoid sexual, foo outside tag should stay untouched.", updated)

        # Disabled flag leaves prompt intact
        same, changed2 = relax_safe_mode_prompt(prompt, remove_sexual=False)
        self.assertFalse(changed2)
        self.assertEqual(same, prompt)

    async def test_content_safety_stage_bypass_for_admin_only(self) -> None:
        blocked_events: list[str] = []

        class _FakeContentSafetyStage:
            async def process(self, event, check_text=None):
                blocked_events.append(f"{event.get_sender_id()}:{check_text is not None}")
                event.stop_event()
                yield None

        cfg = GuardConfig()
        install_content_safety_bypass_guard(
            _FakeContentSafetyStage,
            cfg,
            admin_ids_getter=lambda: ("10001",),
        )
        try:
            stage = _FakeContentSafetyStage()
            admin_ev = _FakeEvent(sender_id="10001", role="admin")
            member_ev = _FakeEvent(sender_id="20002", role="member")

            # Admin inbound and response checks are bypassed cleanly
            admin_yields = [x async for x in stage.process(admin_ev)]
            admin_resp_yields = [x async for x in stage.process(admin_ev, check_text="resp")]
            self.assertEqual(admin_yields, [])
            self.assertEqual(admin_resp_yields, [])
            self.assertFalse(admin_ev.stopped)

            # Member still goes through original ContentSafetyCheckStage
            member_yields = [x async for x in stage.process(member_ev)]
            self.assertEqual(member_yields, [None])
            self.assertTrue(member_ev.stopped)
            self.assertEqual(blocked_events, ["20002:False"])
        finally:
            uninstall_content_safety_bypass_guard(_FakeContentSafetyStage)
            self.assertFalse(getattr(_FakeContentSafetyStage, "_rg_content_safety_installed", False))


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

    async def test_runner_hook_marks_switch_and_propagates_turn_context(self) -> None:
        cfg = GuardConfig(slow_notice_delay_sec=0.05)
        monitor = TurnMonitor(cfg)
        admin_event = _FakeEvent(sender_id="10001", role="admin")
        member_event = _FakeEvent(sender_id="20002", role="member")
        captured_xai_tools: list[list | None] = []
        captured_gemini_thresholds: list[list[str]] = []

        class _FakeResponsesRes:
            async def create(self, **kwargs):
                captured_xai_tools.append(kwargs.get("tools"))
                return _FakeResponse(completion_text="xai-ok")

        class _FakeXAIProvider:
            def __init__(self):
                self.provider_config = {
                    "id": "xai/grok-4.7",
                    "provider": "xai",
                    "api_base": "https://api.x.ai/v1",
                }
                self.client = types.SimpleNamespace(responses=_FakeResponsesRes())

            async def _query(self, payloads, tools, **kwargs):
                return await self.client.responses.create(model="grok-4.7")

        class _FakeGeminiProvider:
            CATEGORY_MAPPING = {
                "harassment": "HARM_HARASSMENT",
                "dangerous_content": "HARM_DANGEROUS",
            }
            THRESHOLD_MAPPING = {
                "BLOCK_NONE": "BLOCK_NONE",
                "BLOCK_MEDIUM_AND_ABOVE": "BLOCK_MEDIUM_AND_ABOVE",
            }

            def __init__(self):
                self.provider_config = {"id": "google_gemini/gemini-helium"}
                self.safety_settings = [
                    _FakeSafetySetting("HARM_HARASSMENT", "BLOCK_MEDIUM_AND_ABOVE"),
                    _FakeSafetySetting("HARM_DANGEROUS", "BLOCK_MEDIUM_AND_ABOVE"),
                ]

            async def _prepare_conversation(self, payloads):
                return payloads

            async def _prepare_query_config(self):
                return _FakeGenConfig(self.safety_settings)

            async def _query(self, payloads, tools, **kwargs):
                gcfg = await self._prepare_query_config()
                captured_gemini_thresholds.append([s.threshold for s in gcfg.safety_settings])
                return _FakeResponse(completion_text="gemini-ok")

        class _FakeRunner:
            def __init__(self, ev, prov):
                self.run_context = types.SimpleNamespace(
                    context=types.SimpleNamespace(event=ev)
                )
                self.provider = prov

            async def _iter_llm_responses(self, include_model: bool = True):
                yield await self.provider._query({}, None)

        install_xai_web_search_guard(_FakeXAIProvider, cfg)
        install_gemini_guards(_FakeGeminiProvider, cfg)
        install_runner_fallback_hook(
            _FakeRunner,
            monitor,
            safety_bypass_checker=lambda ev: is_safety_bypass_event(ev, cfg),
        )
        try:
            xai_prov = _FakeXAIProvider()
            gemini_prov = _FakeGeminiProvider()

            monitor.begin_turn(admin_event, send_fn=lambda _e, _t: asyncio.sleep(0))
            runner_xai = _FakeRunner(admin_event, xai_prov)
            _ = [r async for r in runner_xai._iter_llm_responses(include_model=False)]
            self.assertEqual(monitor.get_state(admin_event).switched_to_provider_id, "xai/grok-4.7")
            self.assertEqual(
                captured_xai_tools,
                [[{"type": "web_search"}, {"type": "x_search"}]],
            )

            # Gemini admin turn -> BLOCK_NONE, member turn -> BLOCK_MEDIUM_AND_ABOVE
            runner_gm_admin = _FakeRunner(admin_event, gemini_prov)
            _ = [r async for r in runner_gm_admin._iter_llm_responses(include_model=True)]
            runner_gm_member = _FakeRunner(member_event, gemini_prov)
            _ = [r async for r in runner_gm_member._iter_llm_responses(include_model=True)]
            self.assertEqual(
                captured_gemini_thresholds,
                [
                    ["BLOCK_NONE", "BLOCK_NONE"],
                    ["BLOCK_MEDIUM_AND_ABOVE", "BLOCK_MEDIUM_AND_ABOVE"],
                ],
            )
        finally:
            monitor.cancel_all()
            uninstall_runner_fallback_hook(_FakeRunner)
            uninstall_gemini_guards(_FakeGeminiProvider)
            uninstall_xai_web_search_guard(_FakeXAIProvider)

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


class SafeModeCommandTests(unittest.TestCase):
    def test_help_menu_is_single_minimal_entry(self) -> None:
        non_empty = [line.strip() for line in HELP_MENU.splitlines() if line.strip()]
        self.assertEqual(len(non_empty), 2)
        self.assertIn("/safe_mode", non_empty[1])
        for sub in ("add", "del", "clear", "allow_sexual", "status", "list"):
            self.assertNotIn(sub, HELP_MENU)

    def test_extract_mentioned_ids_filters_self_and_all(self) -> None:
        class _FakeAt:
            def __init__(self, qq):
                self.qq = qq

        class _FakeMsgEvent:
            def get_self_id(self):
                return "90000"

            def get_messages(self):
                return [
                    types.SimpleNamespace(text="/safe_mode add "),
                    _FakeAt("90000"),
                    _FakeAt("all"),
                    _FakeAt("30001"),
                    _FakeAt("30001"),
                    _FakeAt("30002"),
                ]

        self.assertEqual(extract_mentioned_ids(_FakeMsgEvent()), ["30001", "30002"])

    def test_safe_mode_command_flow_and_persistence(self) -> None:
        raw_cfg: dict = {
            "enabled": True,
            "admin_safety_bypass": True,
            "safe_mode_remove_sexual": True,
            "safety_bypass_whitelist": [],
        }
        state = {"cfg": GuardConfig.from_mapping(raw_cfg), "saves": 0}

        def apply_and_save(updates: dict) -> GuardConfig:
            raw_cfg.update(updates)
            state["saves"] += 1
            state["cfg"] = GuardConfig.from_mapping(raw_cfg)
            return state["cfg"]

        # 1. Default status
        out = handle_safe_mode_command(
            "",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("安全模式状态", out)
        self.assertIn("（空）", out)

        # 2. Add multiple IDs + mention + duplicate
        out_add = handle_safe_mode_command(
            "add 30001, 30002",
            cfg=state["cfg"],
            admin_ids=("10001",),
            mentioned_ids=("30003",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("30003", out_add)
        self.assertIn("30001", out_add)
        self.assertIn("30002", out_add)
        self.assertEqual(state["cfg"].safety_bypass_whitelist, ("30003", "30001", "30002"))
        self.assertEqual(state["saves"], 1)

        # Duplicate add triggers no redundant save
        out_dup = handle_safe_mode_command(
            "add 30001",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("已在白名单中", out_dup)
        self.assertEqual(state["saves"], 1)

        # 3. Delete one user and try deleting admin (helpful note)
        out_del = handle_safe_mode_command(
            "del 30002 10001",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("已从免风控白名单移除：30002", out_del)
        self.assertIn("属于管理员", out_del)
        self.assertEqual(state["cfg"].safety_bypass_whitelist, ("30003", "30001"))

        # 4. Toggle admin & allow_sexual
        out_admin = handle_safe_mode_command(
            "admin off",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("关闭管理员自动免风控", out_admin)
        self.assertFalse(state["cfg"].admin_safety_bypass)

        out_sex = handle_safe_mode_command(
            "allow_sexual off",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("恢复普通群员", out_sex)
        self.assertFalse(state["cfg"].safe_mode_remove_sexual)

        # 5. Clear whitelist
        out_clr = handle_safe_mode_command(
            "clear",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=apply_and_save,
        )
        self.assertIn("移除 2 人", out_clr)
        self.assertEqual(state["cfg"].safety_bypass_whitelist, ())

        # 6. Persistence failure surfaces cleanly
        def failing_save(_updates: dict) -> GuardConfig:
            raise OSError("disk full")

        out_fail = handle_safe_mode_command(
            "add 40001",
            cfg=state["cfg"],
            admin_ids=("10001",),
            apply_and_save=failing_save,
        )
        self.assertIn("保存白名单失败", out_fail)



class TestXaiReasoningSanitizerAndCompressionFallback(unittest.TestCase):
    def test_sanitize_xai_responses_input_strips_history_and_oversized_reasoning(self) -> None:
        big_enc = "x" * 10000
        payload = {
            "model": "grok-4.7",
            "input": [
                {"type": "message", "role": "user", "content": "q1"},
                {"type": "reasoning", "id": "rs_old", "encrypted_content": big_enc},
                {"type": "message", "role": "assistant", "content": "a1"},
                {"type": "message", "role": "user", "content": "q2"},
                {"type": "reasoning", "id": "rs_small_cur", "encrypted_content": "short"},
                {"type": "function_call", "call_id": "c1", "name": "foo", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "ok"},
                {"type": "reasoning", "id": "rs_big_cur", "encrypted_content": big_enc},
            ],
        }
        snapshot = copy.deepcopy(payload)
        sanitized, stats = sanitize_xai_responses_input(
            payload,
            strip_history_reasoning=True,
            max_reasoning_chars=8000,
        )
        self.assertEqual(payload, snapshot)
        self.assertEqual(stats["dropped_history_reasoning"], 1)
        self.assertEqual(stats["dropped_oversized_reasoning"], 1)
        self.assertGreater(stats["dropped_chars"], 20000)
        remaining_ids = [
            item.get("id") or item.get("role") or item.get("type")
            for item in sanitized["input"]
        ]
        self.assertEqual(
            remaining_ids,
            ["user", "assistant", "user", "rs_small_cur", "function_call", "function_call_output"],
        )

    def test_xai_guard_sanitizes_input_even_when_web_search_disabled(self) -> None:
        captured: list[dict] = []

        class FakeResponsesProvider:
            def __init__(self, host: str) -> None:
                self.provider_config = {"provider": "xai" if "x.ai" in host else "openai"}
                self.client = types.SimpleNamespace(
                    base_url=types.SimpleNamespace(host=host),
                    responses=None,
                )

            async def _query(self, payloads, tools, *args, **kwargs):
                captured.append(copy.deepcopy(payloads))
                return "ok"

        cfg = GuardConfig(
            enabled=True,
            xai_native_web_search=False,
            xai_native_x_search=False,
            xai_strip_history_reasoning=True,
            xai_max_reasoning_chars=8000,
        )
        install_xai_web_search_guard(FakeResponsesProvider, cfg)
        try:
            xai_p = FakeResponsesProvider("api.x.ai")
            openai_p = FakeResponsesProvider("api.openai.com")
            payload = {
                "input": [
                    {"type": "message", "role": "user", "content": "hi"},
                    {"type": "reasoning", "id": "rs_1", "encrypted_content": "A" * 50000},
                    {"type": "message", "role": "assistant", "content": "yo"},
                    {"type": "message", "role": "user", "content": "next"},
                ]
            }
            asyncio.run(xai_p._query(payload, None))
            asyncio.run(openai_p._query(payload, None))
            self.assertEqual(len(captured[0]["input"]), 3)
            self.assertEqual(len(captured[1]["input"]), 4)
        finally:
            uninstall_xai_web_search_guard(FakeResponsesProvider)

    def test_context_compression_guard_forces_truncation_on_silent_noop(self) -> None:
        def make_msg(role: str, text: str, enc_len: int = 0) -> dict:
            parts = [{"type": "text", "text": text}]
            if enc_len:
                parts.append({"type": "think", "think": "", "encrypted": "E" * enc_len})
            return {"role": role, "content": parts}

        msgs = [
            make_msg("system", "sys"),
            make_msg("user", "poison turn"),
            make_msg("assistant", "reply1", enc_len=80000),
            make_msg("user", "turn2"),
            make_msg("assistant", "reply2", enc_len=80000),
            make_msg("user", "current question"),
        ]

        class FakeCompressor:
            def should_compress(self, _msgs, tokens: int, max_tokens: int) -> bool:
                return tokens >= int(max_tokens * 0.82)

        class FakeCounter:
            def count_tokens(self, ms, trusted_token_usage: int = 0) -> int:
                return trusted_token_usage if trusted_token_usage > 0 else len(ms) * 100

        class FakeContextManager:
            def __init__(self, should_succeed: bool) -> None:
                self.should_succeed = should_succeed
                self.config = types.SimpleNamespace(max_context_tokens=30000)
                self.compressor = FakeCompressor()
                self.token_counter = FakeCounter()

            async def _run_compression(self, messages, prev_tokens: int):
                if self.should_succeed:
                    return [messages[0], make_msg("user", "summary"), messages[-1]]
                return messages

        cfg = GuardConfig(enabled=True, context_compression_fallback_truncate=True)
        install_context_compression_guard(FakeContextManager, cfg)
        try:
            cm_fail = FakeContextManager(should_succeed=False)
            out = asyncio.run(cm_fail._run_compression(msgs, prev_tokens=150000))
            self.assertIsNot(out, msgs)
            self.assertEqual(out[0]["role"], "system")
            self.assertEqual(out[-1]["content"][0]["text"], "current question")
            self.assertLess(len(out), len(msgs))
            self.assertFalse(any(m["content"][0]["text"] == "poison turn" for m in out))

            cm_ok = FakeContextManager(should_succeed=True)
            out_ok = asyncio.run(cm_ok._run_compression(msgs, prev_tokens=150000))
            self.assertEqual(len(out_ok), 3)
            self.assertEqual(out_ok[1]["content"][0]["text"], "summary")

            single = [make_msg("system", "sys"), make_msg("user", "only question")]
            out_single = asyncio.run(cm_fail._run_compression(single, prev_tokens=150000))
            self.assertEqual(len(out_single), 2)
        finally:
            uninstall_context_compression_guard(FakeContextManager)
            self.assertFalse(hasattr(FakeContextManager, "_rg_ctx_comp_installed"))

if __name__ == "__main__":
    unittest.main()
