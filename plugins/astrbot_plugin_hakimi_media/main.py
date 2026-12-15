import asyncio
import base64
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import wave

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain, Record
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.datetime_utils import generate_timestamp_id


VOICE_ONCE = 'hakimi_media_voice_once'
DEFAULT_VOICE_STYLE = ''

CHAT_AUDIO_FILTER = (
    'highpass=f=95,'
    'equalizer=f=280:t=q:w=1.2:g=-2.5,'
    'equalizer=f=3200:t=q:w=1.2:g=2.0,'
    'lowpass=f=10500,'
    'alimiter=limit=0.63:attack=3:release=40:level=false,'
    'afade=t=in:st=0:d=0.015,'
    'adelay=40:all=1,'
    'apad=pad_dur=0.06'
)

HELP_MENU = (
    '\n\n语音与绘图\n'
    '/voice（别名 /v、/语音）单次甜美小猫声线语音回复，之后恢复文字\n'
    '/draw（别名 /画图、/生图）按描述生成图片'
)

_STAGE_DIRECTION_RE = re.compile(
    r'（[^（）]{1,20}(?:耳|尾|猫|星|眨|晃|摇|蹭|盯|趴|舔|竖|抖|闪|翘|撇|哼|笑|气|爪|毛|眸|瞳|头|脸|手|窝|卷|伸|缩)[^（）]{0,12}）'
)
_MD_LINK_RE = re.compile(r'\[([^\]]+)\]\([^)]+\)')
_MD_CODE_RE = re.compile(r'`([^`]+)`')
_MD_BOLD_RE = re.compile(r'(\*\*|__)(.+?)\1')
_MD_HEADING_RE = re.compile(r'(?m)^\s{0,3}#{1,6}\s+')
_MD_BULLET_RE = re.compile(r'(?m)^\s*[-*+]\s+')
_MULTI_SPACE_RE = re.compile(r'[ \t]{2,}')
_MULTI_NEWLINE_RE = re.compile(r'\n{2,}')


def prepare_tts_text(text: str) -> str:
    """Clean markdown formatting and short cat-action stage directions for TTS."""
    raw = text.strip()
    if not raw:
        return ''
    cleaned = _STAGE_DIRECTION_RE.sub('', raw)
    cleaned = _MD_LINK_RE.sub(r'\1', cleaned)
    cleaned = _MD_CODE_RE.sub(r'\1', cleaned)
    cleaned = _MD_BOLD_RE.sub(r'\2', cleaned)
    cleaned = _MD_HEADING_RE.sub('', cleaned)
    cleaned = _MD_BULLET_RE.sub('', cleaned)
    cleaned = cleaned.replace('*', '')
    cleaned = _MULTI_SPACE_RE.sub(' ', cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub('\n', cleaned).strip()
    return cleaned or raw


def normalize_wav(path: str) -> None:
    target = Path(path)
    with wave.open(str(target), 'rb') as audio:
        payload = audio.readframes(audio.getnframes())
    if payload[:4] == b'RIFF' and payload[8:12] == b'WAVE':
        with wave.open(io.BytesIO(payload), 'rb') as audio:
            if audio.getnframes() < 1:
                raise ValueError('Empty audio output')
        target.write_bytes(payload)
    try:
        os.chmod(target, 0o644)
    except OSError:
        pass


def write_wav_bytes(data: bytes, path: str) -> str:
    """Validate and write WAV (or raw 24kHz mono PCM16) audio bytes to path."""
    if not data:
        raise ValueError('Empty audio payload')
    target = Path(path)
    if data[:4] == b'RIFF' and data[8:12] == b'WAVE':
        with wave.open(io.BytesIO(data), 'rb') as audio:
            if audio.getnframes() < 1:
                raise ValueError('Empty WAV audio output')
        target.write_bytes(data)
    else:
        with wave.open(str(target), 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(data)
    try:
        os.chmod(target, 0o644)
    except OSError:
        pass
    return str(target)


def polish_wav_for_chat(path: str) -> None:
    """Apply anti-clipping headroom, de-mud EQ, and soft edge padding for QQ SILK."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        return
    target = Path(path)
    polished = target.with_suffix('.polished.wav')
    try:
        subprocess.run(
            [
                ffmpeg,
                '-y',
                '-i',
                str(target),
                '-af',
                CHAT_AUDIO_FILTER,
                '-ac',
                '1',
                '-ar',
                '24000',
                '-sample_fmt',
                's16',
                str(polished),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        with wave.open(str(polished), 'rb') as audio:
            if audio.getnframes() < 1:
                raise ValueError('Empty polished audio')
        os.replace(polished, target)
        try:
            os.chmod(target, 0o644)
        except OSError:
            pass
    except Exception as error:
        logger.warning('Hakimi audio polish skipped (%s)', type(error).__name__)
        polished.unlink(missing_ok=True)


class HakimiMedia(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

    async def _synthesize_via_interactions(self, provider, spoken_text: str) -> str:
        client = getattr(provider, 'client', None)
        interactions = getattr(client, 'interactions', None)
        model = getattr(provider, 'model', '')
        voice_name = getattr(provider, 'voice_name', '')
        if interactions is None or not model or not voice_name:
            raise RuntimeError('Interactions TTS unsupported by provider')

        voice_style = str(self.config.get('voice_style', DEFAULT_VOICE_STYLE) or '').strip()
        content_item: dict = {'type': 'text', 'text': spoken_text}
        if voice_style:
            content_item['annotations'] = [
                {
                    'type': 'speech_metadata',
                    'style': voice_style,
                }
            ]

        interaction = await interactions.create(
            model=model,
            input=[{'type': 'user_input', 'content': [content_item]}],
            response_format={'type': 'audio'},
            generation_config={'speech_config': [{'voice': voice_name}]},
        )
        output_audio = getattr(interaction, 'output_audio', None)
        raw = getattr(output_audio, 'data', None)
        if not raw:
            raise RuntimeError('No audio content returned from Gemini Interactions TTS')
        audio_bytes = base64.b64decode(raw) if isinstance(raw, str) else bytes(raw)
        temp_dir = get_astrbot_temp_path()
        path = os.path.join(temp_dir, f'hakimi_tts_{generate_timestamp_id()}.wav')
        return write_wav_bytes(audio_bytes, path)

    async def synthesize_voice(self, provider, text: str) -> str:
        spoken_text = prepare_tts_text(text)
        client = getattr(provider, 'client', None)
        path = None
        if getattr(client, 'interactions', None) is not None and str(
            getattr(provider, 'model', '')
        ).startswith('gemini-3.8'):
            try:
                path = await self._synthesize_via_interactions(provider, spoken_text)
            except Exception as error:
                logger.warning(
                    'Hakimi Interactions TTS failed (%s), falling back to provider.get_audio',
                    type(error).__name__,
                )
        if path is None:
            path = await provider.get_audio(spoken_text)
            normalize_wav(path)
        await asyncio.to_thread(polish_wav_for_chat, path)
        return path

    @filter.command('voice', alias={'v', '语音'})
    async def voice(self, event: AstrMessageEvent, prompt: GreedyStr):
        """仅用甜美小猫声线语音回答这次请求，例如 /voice 简短介绍一下你自己。"""
        event.should_call_llm(False)
        if not prompt.strip():
            yield event.plain_result(
                '用法：/voice 你的问题（或 /v 你的问题、/语音 你的问题）。仅本次回复使用甜美小猫声线语音，之后恢复文字。'
            )
            return
        if self.context.get_provider_by_id(self.config['tts_provider_id']) is None:
            yield event.plain_result('语音服务暂不可用，请联系管理员。')
            return
        manager = self.context.conversation_manager
        origin = event.unified_msg_origin
        conversation_id = await manager.get_curr_conversation_id(origin)
        if not conversation_id:
            conversation_id = await manager.new_conversation(
                origin, platform_id=event.get_platform_id()
            )
        conversation = await manager.get_conversation(origin, conversation_id)
        event.set_extra(VOICE_ONCE, True)
        event.set_extra('enable_streaming', False)
        yield event.request_llm(prompt=prompt.strip(), conversation=conversation)

    @filter.on_decorating_result()
    async def decorate_voice(self, event: AstrMessageEvent):
        result = event.get_result()
        if not event.get_extra(VOICE_ONCE, False) or result is None or not result.is_llm_result():
            return
        event.set_extra(VOICE_ONCE, False)
        text = '\n'.join(part.text for part in result.chain if isinstance(part, Plain)).strip()
        if not text:
            return
        try:
            provider = self.context.get_provider_by_id(self.config['tts_provider_id'])
            if provider is None:
                raise RuntimeError('TTS provider unavailable')
            path = await self.synthesize_voice(provider, text)
            audio = Record.fromFileSystem(path, text=text)
        except Exception as error:
            logger.warning('Hakimi voice synthesis failed (%s)', type(error).__name__)
            result.chain.append(Plain('语音合成暂时失败，本次保留文字回复。'))
            return
        chain = []
        inserted = False
        for part in result.chain:
            if isinstance(part, Plain):
                if not inserted:
                    chain.append(audio)
                    inserted = True
            else:
                chain.append(part)
        result.chain = chain

    @filter.on_decorating_result()
    async def append_help_menu(self, event: AstrMessageEvent):
        """Append media commands to the built-in help result."""
        handlers = event.get_extra('activated_handlers', [])
        if not any(
            handler.handler_module_path == 'astrbot.builtin_stars.builtin_commands.main'
            and handler.handler_name == 'help'
            for handler in handlers
        ):
            return
        result = event.get_result()
        if result is None or not result.chain:
            return
        if any(
            isinstance(component, Plain) and HELP_MENU in component.text
            for component in result.chain
        ):
            return
        result.chain.append(Plain(text=HELP_MENU))

    async def generate_image(self, prompt: str):
        response = await self.context.llm_generate(
            chat_provider_id=self.config['image_provider_id'],
            prompt=prompt,
            contexts=[],
        )
        chain = response.result_chain
        if chain is None or not any(isinstance(part, Image) for part in chain.chain):
            raise RuntimeError('Image provider returned no image')
        return chain

    @filter.command('draw', alias={'画图', '生图'})
    async def draw(self, event: AstrMessageEvent, prompt: GreedyStr):
        """生成图片，例如 /draw 一只蓝紫色的星芒猫。"""
        event.should_call_llm(False)
        if not prompt.strip():
            yield event.plain_result('用法：/draw 图片描述，也可以使用 /画图 或 /生图。')
            return
        try:
            chain = await self.generate_image(prompt.strip())
            yield event.chain_result(chain.chain)
        except Exception as error:
            logger.warning('Hakimi image generation failed (%s)', type(error).__name__)
            yield event.plain_result('图片生成暂时失败，请稍后重试。')

    @filter.llm_tool(name='hakimi_generate_image')
    async def image_tool(self, event: AstrMessageEvent, prompt: str) -> str:
        """仅在用户明确要求绘制或生成新图片时调用。不能用于下载已有图片、视频解析或链接搬运。

        Args:
            prompt(str): 用户要求生成的图片内容、风格与构图描述。
        """
        try:
            chain = await self.generate_image(prompt)
            await event.send(chain)
            return '图片已经生成并发送给用户。'
        except Exception as error:
            logger.warning('Hakimi image tool failed (%s)', type(error).__name__)
            return '图像生成失败，未向用户发送图片，请告知用户稍后重试。'
