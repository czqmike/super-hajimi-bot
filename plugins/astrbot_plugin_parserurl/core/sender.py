from collections.abc import Awaitable, Callable
from itertools import chain
from pathlib import Path

from astrbot.api import logger
from astrbot.core.message.components import (
    BaseMessageComponent,
    File,
    Image,
    Node,
    Nodes,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from astrbot.api.all import MessageChain

import asyncio

from .config import PluginConfig
from .data import (
    AudioContent,
    DynamicContent,
    FileContent,
    GraphicsContent,
    ImageContent,
    ParseResult,
    SendGroup,
    TextContent,
    VideoContent,
)
from .exception import (
    DownloadException,
    DownloadLimitException,
    DurationLimitException,
    SizeLimitException,
    VideoDownloadSkippedException,
    ZeroSizeException,
)
from .forward_level import (
    ForwardLevel,
    cancel_task_safely,
    normalize_forward_level,
)
from .render import Renderer

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from astrbot.core.star.context import Context

def _format_duration_cn(seconds: float) -> str:
    total_sec = max(int(round(seconds)), 0)
    hours, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}小时{mins}分{secs:02d}秒"
    if mins > 0:
        return f"{mins}分{secs:02d}秒" if secs else f"{mins}分钟"
    return f"{secs}秒"


def format_size_limit_tip(
    exc: SizeLimitException | None = None,
    default_max_mb: int | None = None,
) -> str:
    """按哈基米人设生成视频文件超限失败提示（短句、无 emoji、无括号动作）。"""
    actual_mb = getattr(exc, "actual_size_mb", None) if exc else None
    limit_mb = getattr(exc, "max_size_mb", None) if exc else None
    if limit_mb is None:
        limit_mb = default_max_mb
    if actual_mb is not None and limit_mb is not None:
        return f"唔，这个视频足足有 {actual_mb:.1f} MB，超过了 {limit_mb} MB 的搬运上限，本咪塞不进去啦。"
    if limit_mb is not None:
        return f"唔，这个视频超过 {limit_mb} MB 的搬运上限啦，本咪塞不进去呢。"
    return "唔，这个视频太大了，超过搬运上限啦，本咪塞不进去呢。"


def format_duration_limit_tip(
    exc: DurationLimitException | None = None,
    default_max_minutes: int | None = None,
) -> str:
    """按哈基米人设生成视频时长超限失败提示（短句、无 emoji、无括号动作）。"""
    duration_seconds = getattr(exc, "duration_seconds", None) if exc else None
    limit_min = getattr(exc, "max_minutes", None) if exc else None
    if limit_min is None:
        limit_min = default_max_minutes
    if duration_seconds is not None and limit_min is not None:
        dur_str = _format_duration_cn(duration_seconds)
        return f"唔，这个视频有 {dur_str}，超过了 {limit_min} 分钟的搬运上限啦，太长了本咪啃不动呢。"
    if limit_min is not None:
        return f"唔，这个视频超过 {limit_min} 分钟的搬运上限啦，太长了本咪啃不动呢。"
    return "唔，这个视频太长了，超过搬运上限啦，本咪啃不动呢。"


class MessageSender:
    """
    消息发送器

    职责：
    - 根据解析结果（ParseResult）规划发送策略
    - 控制是否渲染卡片、是否强制合并转发
    - 将不同类型的内容转换为 AstrBot 消息组件并发送

    重要原则：
    - 不在此处做解析
    - 不在此处决定“内容是什么”
    - 只负责“怎么发”
    """

    def __init__(self, config: PluginConfig, renderer: Renderer):
        self.cfg = config
        self.renderer = renderer

    def _to_file_uri(self, path: Path) -> str:
        if not path.is_absolute():
            path = path.resolve()
        return path.as_uri()

    @staticmethod
    def _iter_contents(result: ParseResult):
        return chain(result.contents, result.repost.contents if result.repost else ())

    @staticmethod
    def _is_video_content(cont) -> bool:
        return isinstance(cont, (VideoContent, DynamicContent))

    @classmethod
    def _cancel_content_tasks(cls, contents, *, cancel_cover: bool = True) -> None:
        for cont in contents:
            cancel_task_safely(getattr(cont, "path_task", None))
            if cancel_cover and isinstance(cont, VideoContent):
                cancel_task_safely(cont.cover)

    @classmethod
    def _cancel_card_asset_tasks(cls, result: ParseResult) -> None:
        if result.author is not None:
            cancel_task_safely(result.author.avatar)
        cancel_task_safely(result.cover)
        for cont in result.contents:
            if isinstance(cont, VideoContent):
                cancel_task_safely(cont.cover)
        for group in result.send_groups:
            for cont in group.contents:
                if isinstance(cont, VideoContent):
                    cancel_task_safely(cont.cover)
        if result.repost is not None:
            cls._cancel_card_asset_tasks(result.repost)

    @classmethod
    def _cancel_all_media_tasks(
        cls, result: ParseResult, *, cancel_cover: bool = True
    ) -> None:
        cls._cancel_content_tasks(result.contents, cancel_cover=cancel_cover)
        for group in result.send_groups:
            cls._cancel_content_tasks(group.contents, cancel_cover=cancel_cover)
        if result.repost is not None:
            cls._cancel_all_media_tasks(result.repost, cancel_cover=cancel_cover)

    def _build_send_plan(
        self,
        result: ParseResult,
        contents: list | tuple | None = None,
        *,
        force_merge_override: bool | None = None,
        render_card_override: bool | None = None,
    ) -> dict:
        """
        根据解析结果生成发送计划（plan）

        plan 只做“策略决策”，不做任何 IO 或发送动作。
        后续发送流程严格按 plan 执行，避免逻辑分散。
        """
        light, heavy = [], []

        # 合并主内容 + 转发内容，统一参与发送策略计算
        iterable = contents if contents is not None else self._iter_contents(result)
        for cont in iterable:
            match cont:
                case ImageContent() | GraphicsContent() | TextContent():
                    light.append(cont)
                case VideoContent() | AudioContent() | FileContent() | DynamicContent():
                    heavy.append(cont)
                case _:
                    light.append(cont)
        
        render_card = True 
        
        if render_card_override is not None:
            render_card = render_card_override

        # 预览卡片不计入转发阈值，仅按解析结果内容数量判断
        seg_count = len(light) + len(heavy)

        force_merge = seg_count >= self.cfg.forward_threshold
        if force_merge_override is not None:
            force_merge = force_merge_override

        return {
            "light": light,
            "heavy": heavy,
            "render_card": render_card,
            # 预览卡片：仅在“渲染卡片 + 不合并”时独立发送
            # "preview_card": render_card and not force_merge,
            "force_merge": force_merge,
        }

    async def _build_segments(
        self,
        result: ParseResult,
        plan: dict,
        *,
        notice_segs: list[BaseMessageComponent] | None = None,
    ) -> list[BaseMessageComponent]:
        """
        根据发送计划构建消息段列表

        这里负责：
        - 下载媒体
        - 转换为 AstrBot 消息组件
        """
        segs: list[BaseMessageComponent] = []

        # 合并转发时，卡片以内联形式作为一个消息段参与合并
        # 取消原分开的，只要有渲染卡片就统一加入前面消息列表中
        if plan["render_card"]:
            if image_path := await self.renderer.render_card(result):
                segs.append(Image.fromFileSystem(str(image_path)))

        # 轻媒体处理
        for cont in plan["light"]:
            if isinstance(cont, TextContent):
                if cont.text:
                    segs.append(Plain(cont.text))
                continue

            try:
                path: Path = await cont.get_path()
            except (DownloadLimitException, ZeroSizeException):
                continue
            except DownloadException:
                if self.cfg.show_download_fail_tip:
                    segs.append(Plain("此项媒体下载失败\n"))
                continue

            match cont:
                case ImageContent():
                    segs.append(Image.fromFileSystem(str(path)))
                case GraphicsContent() as g:
                    segs.append(Image.fromFileSystem(str(path)))
                    # GraphicsContent 允许携带补充文本
                    if g.text:
                        segs.append(Plain(g.text))
                    if g.alt:
                        segs.append(Plain(g.alt))

        target_notices = notice_segs if notice_segs is not None else segs

        # 重媒体处理
        for cont in plan["heavy"]:
            try:
                path: Path = await cont.get_path()
            except VideoDownloadSkippedException:
                continue
            except SizeLimitException as exc:
                logger.warning(
                    "此媒体超过设置的大小限制，已跳过发送。若需要发送请在后台配置修改‘整资源最大大小’配置"
                )
                if self.cfg.show_download_fail_tip:
                    target_notices.append(
                        Plain(
                            format_size_limit_tip(
                                exc, getattr(self.cfg, "source_max_size", None)
                            )
                        )
                    )
                continue
            except DurationLimitException as exc:
                logger.warning(f"此媒体超过设置的时长限制，已跳过发送: {exc}")
                if self.cfg.show_download_fail_tip:
                    target_notices.append(
                        Plain(
                            format_duration_limit_tip(
                                exc, getattr(self.cfg, "source_max_minute", None)
                            )
                        )
                    )
                continue
            except DownloadException:
                if self.cfg.show_download_fail_tip:
                    segs.append(Plain("此项媒体下载失败\n"))
                continue

            match cont:
                case VideoContent() | DynamicContent():
                    segs.append(Video.fromFileSystem(str(path)))
                    if isinstance(cont, VideoContent) and cont.notice:
                        target_notices.append(Plain(cont.notice))
                case AudioContent():
                    segs.append(
                        File(name=path.name, file=self._to_file_uri(path))
                        if self.cfg.audio_to_file
                        else Record.fromFileSystem(str(path))
                    )
                case FileContent():
                    segs.append(File(name=path.name, file=self._to_file_uri(path)))

        return segs

    def _merge_segments_if_needed(
        self,
        event: AstrMessageEvent,
        segs: list[BaseMessageComponent],
        force_merge: bool,
    ) -> list[BaseMessageComponent]:
        """
        根据策略决定是否将消息段合并为转发节点

        合并后的消息结构：
        - 每个原始消息段成为一个 Node
        - 统一使用机器人自身身份
        """
        if not force_merge or not segs:
            return segs

        nodes = Nodes([])
        self_id = event.get_self_id()

        for seg in segs:
            nodes.nodes.append(Node(uin=self_id, name="解析器", content=[seg]))

        return [nodes]

    @staticmethod
    def _build_text_fallback(result: ParseResult) -> list[BaseMessageComponent]:
        lines: list[str] = []
        if result.header:
            lines.append(result.header)
        if result.text:
            lines.append(result.text)
        if result.display_url:
            lines.append(result.display_url)
        elif result.extra.get("info"):
            lines.append(str(result.extra["info"]))

        text = "\n".join(line for line in lines if line).strip()
        return [Plain(text)] if text else []

    @staticmethod
    def _build_text_fallback_for_url(result: ParseResult) -> list[BaseMessageComponent]:
        lines: list[str]=[]
        if result.display_url:
            lines.append(result.display_url)
        elif result.extra.get("info"):
            lines.append(str(result.extra["info"]))

        text = "\n".join(line for line in lines if line).strip()
        return [Plain(text)] if text else []


    def _resolve_groups(self, result: ParseResult) -> list[SendGroup]:
        if result.send_groups:
            return result.send_groups
        return [SendGroup(contents=list(MessageSender._iter_contents(result)))]

    async def _send_group(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        group: SendGroup,
        text_segs: list[BaseMessageComponent] | None = None, #文本接收
        on_completion: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[bool, bool]:
        plan = self._build_send_plan(
            result,
            group.contents,
            force_merge_override=group.force_merge,
            render_card_override=group.render_card,
        )

        # 预览卡片和链接文本独立
        preview_segs = []
        if plan["render_card"]:
            if image_path := await self.renderer.render_card(result):
                preview_segs.append(Image.fromFileSystem(str(image_path)))
        
        if text_segs:
            preview_segs.extend(text_segs)

        sent = False
        completion_sent = False
        content_segs: list[BaseMessageComponent] = []
        notice_segs: list[BaseMessageComponent] = []

        # 预览卡片或文字兜底先行发送，完成表情不等待媒体下载
        if preview_segs:
            try:
                await event.send(event.chain_result(preview_segs))
                sent = True
                completion_sent = True
                if on_completion:
                    await on_completion()
            except Exception as e:
                seg_meta = self._collect_seg_meta(preview_segs)
                logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")

        try:
            # 生成正文，设置 plan 里的卡片标识防止重复生成
            plan["render_card"] = False
            content_segs = await self._build_segments(
                result, plan, notice_segs=notice_segs
            )
            
            # 策略
            if plan["force_merge"]:
                # 剩下都合并
                merged_input = [*content_segs, *notice_segs]
                if merged_input:
                    merged_nodes = self._merge_segments_if_needed(
                        event, merged_input, True
                    )
                    await event.send(event.chain_result(merged_nodes))
                    sent = True
                    if content_segs and not completion_sent and on_completion:
                        completion_sent = True
                        await on_completion()
                    
                return sent, completion_sent

            # 4. 未触发以上的策略
            if not content_segs and not notice_segs:
                return sent, completion_sent
                
            normal_segs = []
            heavy_segs = []
            for seg in content_segs:
                if isinstance(seg, (Video, File, Record)):
                    heavy_segs.append(seg)
                else:
                    normal_segs.append(seg)

            if normal_segs:
                await event.send(event.chain_result(normal_segs))
                sent = True

            if notice_segs:
                combined_notice = "\n".join(
                    seg.text
                    for seg in notice_segs
                    if isinstance(seg, Plain) and seg.text
                )
                if combined_notice:
                    reply_notice: list[BaseMessageComponent] = [Plain(combined_notice)]
                    if (
                        isinstance(event, AiocqhttpMessageEvent)
                        and not event.is_private_chat()
                    ):
                        message_id = event.message_obj.message_id
                        if message_id:
                            reply_notice.insert(0, Reply(id=str(message_id)))
                    await event.send(event.chain_result(reply_notice))
                    sent = True
            
            if heavy_segs:
                for heavy_seg in heavy_segs:
                    media_segs = [heavy_seg]
                    if (
                        isinstance(heavy_seg, Video)
                        and isinstance(event, AiocqhttpMessageEvent)
                        and not event.is_private_chat()
                    ):
                        message_id = event.message_obj.message_id
                        if message_id:
                            media_segs.insert(0, Reply(id=str(message_id)))
                    await event.send(event.chain_result(media_segs))
                    sent = True

            if (normal_segs or heavy_segs) and not completion_sent and on_completion:
                completion_sent = True
                await on_completion()

            return sent, completion_sent

        except Exception as e:
            seg_meta = self._collect_seg_meta(
                preview_segs + content_segs + notice_segs
            )
            logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
            return sent, completion_sent

    @staticmethod
    def _collect_seg_meta(segs: list[BaseMessageComponent]) -> list[dict[str, str]]:
        """提取消息段元信息，用于失败日志定位。"""
        meta: list[dict[str, str]] = []

        for seg in segs:
            item = {"type": seg.__class__.__name__}
            for attr in ("file", "path", "url"):
                value = getattr(seg, attr, None)
                if value:
                    item["media"] = str(value)
                    break
            meta.append(item)

        return meta

    async def send_parse_result(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        on_completion: Callable[[], Awaitable[None]] | None = None,
        forward_level: str = ForwardLevel.ALL,
    ) -> bool:
        """
        发送解析结果的统一入口

        执行顺序固定：
        1. 构建发送计划（遵循会话搬运等级）
        2. 发送预览卡片（如有）
        3. 构建消息段
        4. 必要时合并转发
        5. 最终发送
        """
        level = normalize_forward_level(forward_level)
        platform_name = result.platform.display_name

        if level == ForwardLevel.OFF:
            self._cancel_all_media_tasks(result, cancel_cover=True)
            self._cancel_card_asset_tasks(result)
            return False

        groups = self._resolve_groups(result)

        platform_id = result.platform.name
        parser_cfg = getattr(self.cfg.parser, platform_id, None)
        show_detail = getattr(parser_cfg, "show_preview_detail", False) if parser_cfg else False

        if show_detail:
            segs = self._build_text_fallback(result)
        else:
            segs = self._build_text_fallback_for_url(result)

        sent = False
        completion_sent = False
        completion_notified = False

        async def notify_completion():
            nonlocal completion_notified
            if completion_notified:
                return
            completion_notified = True
            if on_completion:
                await on_completion()

        if level == ForwardLevel.INTRO_ONLY:
            preview_segs: list[BaseMessageComponent] = []
            if image_path := await self.renderer.render_card(result):
                preview_segs.append(Image.fromFileSystem(str(image_path)))
            if segs:
                preview_segs.extend(segs)
            elif not preview_segs:
                preview_segs.extend(self._build_text_fallback(result))

            self._cancel_all_media_tasks(result, cancel_cover=True)
            self._cancel_card_asset_tasks(result)

            if not preview_segs:
                logger.warning(f"[{platform_name}] 只搬简介模式下无可发送内容，不执行发送")
                return False
            try:
                await event.send(event.chain_result(preview_segs))
                await notify_completion()
                return True
            except Exception as e:
                seg_meta = self._collect_seg_meta(preview_segs)
                logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
                return False

        if level == ForwardLevel.VIDEO_ONLY:
            video_groups: list[SendGroup] = []
            skipped_contents = []
            for group in groups:
                video_items = [
                    cont for cont in group.contents if self._is_video_content(cont)
                ]
                skipped_contents.extend(
                    cont for cont in group.contents if not self._is_video_content(cont)
                )
                if video_items:
                    video_groups.append(
                        SendGroup(
                            contents=video_items,
                            force_merge=group.force_merge,
                            render_card=False,
                        )
                    )

            self._cancel_content_tasks(skipped_contents, cancel_cover=True)
            self._cancel_card_asset_tasks(result)

            if not video_groups:
                self._cancel_all_media_tasks(result, cancel_cover=True)
                logger.info(
                    f"[{platform_name}] 当前会话为只搬视频模式，解析结果不含视频，跳过发送"
                )
                return False

            for group in video_groups:
                group_sent, group_completion_sent = await self._send_group(
                    event, result, group, None, notify_completion
                )
                sent = group_sent or sent
                completion_sent = group_completion_sent or completion_sent

            return completion_sent

        for i, group in enumerate(groups):
            # 防止如果有多个 group 时重复发送文本，这里仅在最后一个 group 附带文字
            current_text_segs = segs if i == len(groups) - 1 else None
            group_sent, group_completion_sent = await self._send_group(
                event, result, group, current_text_segs, notify_completion
            )
            sent = group_sent or sent
            completion_sent = group_completion_sent or completion_sent

        if not sent:
            if not segs:
                logger.warning(f"[{platform_name}] 平台发送结果为空，不执行发送")
                return False
            try:
                await event.send(event.chain_result(segs))
                completion_sent = True
                await notify_completion()
            except Exception as e:
                seg_meta = self._collect_seg_meta(segs)
                logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
                return False

        return completion_sent

    async def send_proactive_msg(
        self,
        context: "Context",  # AstrBot 的Context
        result: ParseResult,
        sub_groups: list[str],
        sub_users: list[str],
        platforms: list[str],
        dynamic_id: str | None = None,
        platform_botid: list[str] | None = None,
        only_previewCard: bool = False,
    ):
        """
        主动消息发送入口

        """
        # import astrbot.api.message_components as Comp
        # from astrbot.api.all import MessageChain
        # import asyncio

        plan = self._build_send_plan(result, force_merge_override=False)
        preview_segs = []

        if plan["render_card"]:
            if image_path := await self.renderer.render_card(result):
                preview_segs.append(Image.fromFileSystem(str(image_path)))

        text_segs = self._build_text_fallback_for_url(result)
        if text_segs:
            preview_segs.extend(text_segs)

        if only_previewCard:
            content_segs = []
            logger.debug("已开启 only_previewCard，跳过媒体内容的解析与发送。")
        else:
            plan["render_card"] = False
            content_segs = await self._build_segments(result, plan)

        info_segs = list(preview_segs)
        if dynamic_id:
            dynamic_url = f"https://t.bilibili.com/{dynamic_id}"
            #添加 link判断，若是 result 里已有链接则跳过，没有再添加。getattr 获取 text 属性，若没有再转换 str判断
            already_has_link = False
            for seg in info_segs:
                seg_text = getattr(seg, "text", str(seg))
                if dynamic_id in seg_text:
                    already_has_link = True
                    break

            if not already_has_link:
                info_segs.append(Plain(f"链接：{dynamic_url}"))

        info_chain = MessageChain(info_segs) if info_segs else None

        if not info_chain and not content_segs:
            logger.warning("推送内容为空，不发送")
            return

        # chain = MessageChain(all_segs)

        #获取消息发送机器人
        # platform_name=getattr(self.cfg.parsers_template, "platform_name", ["default"])
        if not platforms:
            platforms = ["default"]

        for platform in platforms:
            platform = str(platform).strip()
            if not platform: continue

            if platform_botid and isinstance(platform_botid, list) and str(platform_botid[0]).strip():
                bot_self_id = str(platform_botid[0]).strip()
            else:
                bot_self_id = None
            bot_display_name = "B站动态推送"

            media_chain = None
            if content_segs:
                forward_threshold = getattr(self.cfg, "forward_threshold", 2)
                
                if len(content_segs) >= forward_threshold:
                    # 参考 _merge_segments_if_needed 方法创建一个空的 Nodes 容器然后添加相关富媒体
                    nodes_container = Nodes([])

                    for seg in content_segs:
                        nod = Node(
                            uin=bot_self_id,
                            name=bot_display_name,
                            content=[seg]
                        )
                        nodes_container.nodes.append(nod)

                    # single = Node(
                    #     uin=bot_self_id,
                    #     name=bot_display_name,
                    #     content=content_segs
                    # )
                    # nodes_container.nodes.append(single)

                    media_chain = MessageChain([nodes_container])
                else:
                    media_chain = MessageChain(content_segs)

            # 群
            for g in sub_groups:
                if not g: continue
                try:
                    session = f"{platform}:GroupMessage:{g}"

                    # await astrbotContext.send_message(context, session, chain)
                    # await context.send_message(session, chain)
                    if info_chain:
                        await context.send_message(session, info_chain)
                    if info_chain and media_chain:
                        await asyncio.sleep(0.5)

                    if media_chain:
                        await context.send_message(session, media_chain)
                    logger.info(f"[订阅发送成功] 通过机器人{platform} 发送到群: {g}")
                except Exception as e:
                    logger.error(f"[订阅发送失败] 通过机器人{platform} 发送群 {g} 发送失败: {e}")

            # 个人
            for u in sub_users:
                if not u: continue
                try:
                    session = f"{platform}:FriendMessage:{u}"

                    # await astrbotContext.send_message(context, session, chain)
                    # await context.send_message(session, chain)
                    if info_chain:
                        await context.send_message(session, info_chain)

                    if info_chain and media_chain:
                        await asyncio.sleep(0.5)

                    if media_chain:
                        await context.send_message(session, media_chain)
                    logger.info(f"[订阅发送成功] 通过机器人{platform} 发送到个人: {u}")
                except Exception as e:
                    logger.error(f"[订阅发送失败] 通过机器人{platform} 发送个人 {u} 发送失败: {e}")
