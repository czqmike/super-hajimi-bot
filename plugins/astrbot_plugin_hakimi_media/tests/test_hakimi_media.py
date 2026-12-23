import asyncio
import io
import math
from pathlib import Path
import shutil
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
import wave

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR.parent))
from astrbot_plugin_hakimi_media import main as media_main


def make_wav_bytes(frames: int = 2400, amplitude: int = 30000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        samples = [
            int(amplitude * math.sin(2.0 * math.pi * 600.0 * i / 24000.0))
            for i in range(frames)
        ]
        wf.writeframes(struct.pack(f'<{len(samples)}h', *samples))
    return buf.getvalue()


class FakeToolSet:
    def __init__(self, names):
        self.tools = [SimpleNamespace(name=n) for n in names]

    def remove_tool(self, name):
        self.tools = [t for t in self.tools if t.name != name]

    def names(self):
        return [t.name for t in self.tools]


class HakimiMediaUnitTests(unittest.TestCase):
    def test_prepare_tts_text_cleans_stage_directions_and_markdown(self):
        raw = '（耳朵一竖）**哼**，找本哈基米干嘛呀？（尾尖四角星一闪）看看 [这里](https://example.com) 和 `code` 吧！'
        cleaned = media_main.prepare_tts_text(raw)
        self.assertEqual(cleaned, '哼，找本哈基米干嘛呀？看看 这里 和 code 吧！')

    def test_write_wav_bytes_valid_wav_and_raw_pcm(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / 'wav.wav'
            media_main.write_wav_bytes(make_wav_bytes(160), str(p1))
            with wave.open(str(p1), 'rb') as wf:
                self.assertEqual(wf.getnframes(), 160)

            p2 = Path(tmp) / 'pcm.wav'
            media_main.write_wav_bytes(b'\x00\x02' * 80, str(p2))
            with wave.open(str(p2), 'rb') as wf:
                self.assertEqual(wf.getnframes(), 80)

    def test_polish_wav_limits_peak_and_pads_head(self):
        if not shutil.which('ffmpeg'):
            self.skipTest('ffmpeg not installed')
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'hot.wav'
            p.write_bytes(make_wav_bytes(4800, amplitude=32000))
            media_main.polish_wav_for_chat(str(p))
            with wave.open(str(p), 'rb') as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getframerate(), 24000)

    def test_strip_meme_manager_prompt_removes_markers_preserves_persona(self):
        prompt = (
            '你是哈基米。\n\n'
            '<!-- meme_manager_prompt:start -->\n[表情图片工具] 很多分类...\n<!-- meme_manager_prompt:end -->\n\n'
            '<!-- meme_manager_semantic_prompt:start -->\n语义表情\n<!-- meme_manager_semantic_prompt:end -->'
        )
        cleaned = media_main.strip_meme_manager_prompt(prompt)
        self.assertEqual(cleaned, '你是哈基米。')

    def test_strip_voice_tools_removes_heavy_and_cron_tools(self):
        ts = FakeToolSet(
            [
                'astrbot_execute_shell',
                'astrbot_file_read_tool',
                'hakimi_generate_image',
                'send_meme',
                'group_vote_create',
                'create_cron_job',
                'save_long_term_memory',
                'custom_lightweight_tool',
            ]
        )
        removed = media_main.strip_voice_tools(ts)
        self.assertGreaterEqual(removed, 7)
        self.assertEqual(ts.names(), ['custom_lightweight_tool'])

    def test_trim_voice_contexts_keeps_summary_and_avoids_orphan_tool(self):
        summary = {'role': 'user', 'content': 'Our previous history conversation summary: old stuff'}
        msgs = [summary] + [
            {'role': 'user' if i % 2 == 0 else 'assistant', 'content': f'm{i}'}
            for i in range(20)
        ]
        # Place a tool message at the exact slice boundary
        msgs[-5] = {'role': 'tool', 'content': 'tool_out'}
        orig_len = len(msgs)
        trimmed = media_main.trim_voice_contexts(msgs, max_messages=6)
        self.assertEqual(len(msgs), orig_len)  # original list untouched
        self.assertIs(trimmed[0], summary)
        self.assertNotEqual(trimmed[1]['role'], 'tool')
        self.assertEqual(trimmed[-1]['content'], 'm19')

    def test_optimize_voice_request_only_applies_to_voice_turns(self):
        plugin = media_main.HakimiMedia(SimpleNamespace(), {})
        ts_normal = FakeToolSet(['astrbot_execute_shell', 'send_meme'])
        req_normal = SimpleNamespace(
            system_prompt='Persona\n\n<!-- meme_manager_prompt:start -->\nmeme\n<!-- meme_manager_prompt:end -->',
            func_tool=ts_normal,
            contexts=[{'role': 'user', 'content': f'u{i}'} for i in range(20)],
        )
        ev_normal = SimpleNamespace(get_extra=lambda k, default=None: False)
        asyncio.run(plugin.optimize_voice_request(ev_normal, req_normal))
        self.assertIn('meme_manager_prompt', req_normal.system_prompt)
        self.assertEqual(len(ts_normal.names()), 2)
        self.assertEqual(len(req_normal.contexts), 20)

        ts_voice = FakeToolSet(['astrbot_execute_shell', 'send_meme', 'hakimi_generate_image'])
        req_voice = SimpleNamespace(
            system_prompt='Persona\n\n<!-- meme_manager_prompt:start -->\nmeme\n<!-- meme_manager_prompt:end -->',
            func_tool=ts_voice,
            contexts=[{'role': 'user', 'content': f'u{i}'} for i in range(20)],
        )
        ev_voice = SimpleNamespace(
            get_extra=lambda k, default=None: True if k == media_main.VOICE_ONCE else default
        )
        asyncio.run(plugin.optimize_voice_request(ev_voice, req_voice))
        self.assertEqual(req_voice.system_prompt, 'Persona')
        self.assertEqual(ts_voice.names(), [])
        self.assertEqual(len(req_voice.contexts), 12)


if __name__ == '__main__':
    unittest.main()
