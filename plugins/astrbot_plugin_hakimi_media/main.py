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
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from mcp.types import CallToolResult, ImageContent, TextContent

from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.datetime_utils import generate_timestamp_id

from .web_image_search import search_and_download_images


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
_MEME_MANAGER_BLOCK_RE = re.compile(
    r'(?:\n\n)?<!--\s*meme_manager_[a-z_]*prompt:start\s*-->[\s\S]*?<!--\s*meme_manager_[a-z_]*prompt:end\s*-->',
    re.IGNORECASE,
)
_COMPACTION_SUMMARY_MARKER = 'Our previous history conversation summary:'

VOICE_STRIPPED_TOOLS = frozenset(
    {
        'hakimi_generate_image',
        'hakimi_search_image',
        'send_meme',
        'preview_memes',
        'save_long_term_memory',
        'delete_long_term_memory',
        'get_group_message_history',
        'send_message_to_user',
        'group_vote_create',
        'group_vote_schedule',
        'group_vote_manage',
        'astrbot_execute_shell',
        'astrbot_execute_python',
        'astrbot_file_read_tool',
        'astrbot_shell_session',
        'astrbot_grep_tool',
    }
)
VOICE_STRIPPED_TOOL_PREFIXES = (
    'astrbot_',
    'group_vote_',
    'cron_',
    'create_cron',
    'delete_cron',
    'list_cron',
    'update_cron',
    'toggle_cron',
)


def strip_meme_manager_prompt(prompt: str | None) -> str:
    """Remove meme_manager injected prompt blocks on voice-only turns."""
    if not prompt:
        return ''
    cleaned = _MEME_MANAGER_BLOCK_RE.sub('', prompt)
    return cleaned.strip()


def strip_voice_tools(tool_set) -> int:
    """Remove heavy non-voice tools from a ProviderRequest toolset in-place."""
    if tool_set is None:
        return 0
    names_to_remove = set(VOICE_STRIPPED_TOOLS)
    tools_attr = getattr(tool_set, 'tools', None)
    if isinstance(tools_attr, (list, tuple, set)):
        for tool in tools_attr:
            tname = str(getattr(tool, 'name', '') or '').strip()
            if tname and (
                tname in VOICE_STRIPPED_TOOLS
                or tname.startswith(VOICE_STRIPPED_TOOL_PREFIXES)
            ):
                names_to_remove.add(tname)
    elif isinstance(tools_attr, dict):
        for tname in list(tools_attr.keys()):
            s = str(tname).strip()
            if s and (
                s in VOICE_STRIPPED_TOOLS
                or s.startswith(VOICE_STRIPPED_TOOL_PREFIXES)
            ):
                names_to_remove.add(s)

    removed = 0
    for name in sorted(names_to_remove):
        for method_name in ('remove_tool', 'remove_func'):
            fn = getattr(tool_set, method_name, None)
            if callable(fn):
                try:
                    cur_before = getattr(tool_set, 'tools', None)
                    before = len(cur_before) if hasattr(cur_before, '__len__') else None
                    fn(name)
                    cur_after = getattr(tool_set, 'tools', None)
                    after = len(cur_after) if hasattr(cur_after, '__len__') else None
                    if before is None or (after is not None and after < before):
                        removed += 1
                except Exception:
                    pass
                break
    return removed


def _message_role(msg) -> str:
    if isinstance(msg, dict):
        return str(msg.get('role') or '').lower()
    return str(getattr(msg, 'role', '') or '').lower()


def _message_text(msg) -> str:
    content = msg.get('content') if isinstance(msg, dict) else getattr(msg, 'content', None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
            elif hasattr(item, 'text') and isinstance(item.text, str):
                parts.append(item.text)
        return '\n'.join(parts)
    return ''


def trim_voice_contexts(contexts, max_messages: int) -> list:
    """Return a trimmed shallow list for /voice without mutating saved history.

    Preserves an optional leading compaction summary message and avoids slicing
    onto an orphaned leading `tool` message.
    """
    if not isinstance(contexts, list) or max_messages <= 0 or len(contexts) <= max_messages:
        return list(contexts) if isinstance(contexts, list) else []

    head = []
    body = contexts
    if contexts and _COMPACTION_SUMMARY_MARKER in _message_text(contexts[0]):
        head = [contexts[0]]
        body = contexts[1:]

    keep = max(1, max_messages - len(head))
    if len(body) <= keep:
        return head + list(body)

    tail = list(body[-keep:])
    while len(tail) > 1 and _message_role(tail[0]) == 'tool':
        tail.pop(0)
    return head + tail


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

    @filter.on_llm_request(priority=-10)
    async def optimize_voice_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        """Slim down single-shot /voice LLM requests without touching normal chat or DB history."""
        if not event.get_extra(VOICE_ONCE, False):
            return
        if self.config.get('voice_strip_meme_prompt', True) and req.system_prompt:
            req.system_prompt = strip_meme_manager_prompt(req.system_prompt)
        if self.config.get('voice_strip_tools', True):
            strip_voice_tools(getattr(req, 'func_tool', None))
        try:
            max_msgs = int(self.config.get('voice_max_context_messages', 12))
        except (TypeError, ValueError):
            max_msgs = 12
        if max_msgs > 0 and isinstance(getattr(req, 'contexts', None), list):
            req.contexts = trim_voice_contexts(req.contexts, max_msgs)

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
        """仅在用户明确要求 AI 绘画或创作全新图片时调用。若用户是要找已有的官方立绘、角色图、皮肤图、新闻配图或现实照片等网络图片，请改用 hakimi_search_image；不能用于视频解析或链接搬运。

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

    @filter.llm_tool(name='hakimi_search_image')
    async def search_image_tool(
        self,
        event: AstrMessageEvent,
        query: str,
        count: int = 3,
        source_url: str = '',
    ):
        """搜索网络上的高清真实图片（官方游戏 Wiki 立绘、B站专栏/动态原图、B站视频高清封面、高清网图等），返回候选高清原图供你先目视核验，再由你用 send_message_to_user 发送最准确清晰的图给用户。
        当用户说“来个图 / 发一下 / 发立绘 / 发新皮肤 / 搜张图 / 看看长啥样”等要看已有网图时优先调用本工具；不要用 hakimi_generate_image 冒充真实网图。
        如果你刚通过联网搜索拿到了目标图片直链或包含目标图的网页链接，建议一并传入 source_url 提高命中率。

        Args:
            query(str): 精准的图片搜索关键词，建议包含作品或游戏名、角色官名、画面类型（例如“绝区零 德蕾琪娜 挽昼 立绘”“明日方舟 终末地 庄方宜 旗袍 皮肤”）。
            count(int): 拉取供你目视挑选的高清候选图数量，范围 1 到 4，默认 3。
            source_url(str): 可选。若已拿到具体图片直链或包含目标图的网页链接，传入此参数优先抓取；留空则直接按 query 搜图。
        """
        if not self.config.get('web_image_search_enabled', True):
            return '当前已关闭联网搜图功能。'
        clean_query = str(query or '').strip()
        clean_source = str(source_url or '').strip()
        if not clean_query and not clean_source:
            return '请提供图片搜索关键词（query）或来源链接（source_url）。'

        try:
            max_count = max(1, min(int(self.config.get('web_image_max_count', 4) or 4), 4))
        except (TypeError, ValueError):
            max_count = 4
        try:
            req_count = max(2 if not clean_source else 1, min(int(count or 3), max_count))
        except (TypeError, ValueError):
            req_count = min(3, max_count)

        try:
            fetched = await asyncio.to_thread(
                search_and_download_images,
                clean_query,
                count=req_count,
                source_url=clean_source,
                output_dir=get_astrbot_temp_path(),
                max_count=max_count,
            )
        except Exception as error:
            logger.warning('Hakimi web image search failed (%s)', type(error).__name__)
            return '联网搜图过程中出现异常，未能获取到有效高清图片，请换个关键词重试或如实告知用户。'

        if not fetched:
            return (
                '没有搜到符合清晰度要求的可下载原图（可能是关键词过于模糊、目标图源防盗链拦截，'
                '或刚爆料内容尚未被图库收录）。可以换用官方完整名称/补充 source_url 再试一次，或直接如实告知用户。'
            )

        blocks = []
        valid_count = 0
        for item in fetched:
            fpath = Path(item.path)
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            finally:
                fpath.unlink(missing_ok=True)
            valid_count += 1
            dim = f'{item.width}x{item.height}' if item.width and item.height else item.ext
            blocks.append(
                TextContent(
                    type='text',
                    text=(
                        f'候选 #{valid_count}：{item.title[:60]} | '
                        f'分辨率 {dim} | 来源 {item.source_name} ({item.source_host})'
                    ),
                )
            )
            blocks.append(
                ImageContent(
                    type='image',
                    data=base64.b64encode(raw).decode('ascii'),
                    mimeType=item.mime_type or 'image/jpeg',
                )
            )

        if valid_count == 0:
            return '候选图片缓存读取失败，请稍后重试或如实告知用户。'

        blocks.append(
            TextContent(
                type='text',
                text=(
                    '以上高清候选图已自动缓存为本地文件（对应上方每张图的 path）。请先仔细目视检查实际画面与清晰度：'
                    '1) 只挑选完全符合用户要求、画质清晰、不是攻略横幅/旧图/错角色的图，调用 send_message_to_user(messages=[{"type": "image", "path": "对应缓存路径"}]) 发送给用户；'
                    '2) 如果候选图全都不对题、是旧皮肤或太糊，绝对不要硬发、也不要谎称是新图，可换更精准的关键词或补充 source_url 再搜一次，若仍无高清实图请直接如实说明。'
                ),
            )
        )
        logger.info(
            'Hakimi web image search returned %d HD candidate(s) for review: query=%r sources=%s',
            valid_count,
            clean_query[:60],
            [item.source_name for item in fetched],
        )
        return CallToolResult(content=blocks)
