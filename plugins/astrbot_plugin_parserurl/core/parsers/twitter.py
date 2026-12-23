import asyncio
import base64
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any, Callable, ClassVar
from urllib.parse import parse_qs, urlparse

from aiohttp import ClientError
from astrbot.api import logger
from bs4 import BeautifulSoup, Tag

from ..config import PluginConfig
from ..cookie import CookieJar
from ..data import ParseResult, Platform, VideoContent
from ..download import Downloader
from ..exception import ParseException, SizeLimitException
from ..forward_level import create_skipped_video_task, should_skip_video_download
from ..utils import safe_unlink, sanitize_error_message
from .base import BaseParser, handle

_RESOLUTION_RE = re.compile(r"(\d{3,4})\s*p", re.IGNORECASE)
_DURATION_RE = re.compile(r"^\s*(?:(\d+):)?(\d+):(\d{2})\s*$")
_VIDEO_INDEX_SUFFIX_RE = re.compile(r"/video/(\d+)$")

_TRIM_TARGET_RATIO = 0.94
_RETRIM_RATIOS = (0.88, 0.78)
_FFPROBE_TIMEOUT_SECONDS = 15


@dataclass(frozen=True, slots=True)
class TwitterVideoCandidate:
    url: str
    label: str
    height: int | None
    direct_url: str | None = None


def _extract_direct_twimg_url(url: str) -> str | None:
    """从 xdown/snapcdn JWT token 中安全提取 *.twimg.com 直链（仅用于哈希/兜底）。"""
    try:
        token = parse_qs(urlparse(url).query).get("token", [""])[0]
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload_b64 = parts[1] + ("=" * (-len(parts[1]) % 4))
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        direct = payload.get("url")
        if not isinstance(direct, str):
            return None
        parsed = urlparse(direct)
        host = (parsed.hostname or "").lower()
        if parsed.scheme == "https" and (
            host == "video.twimg.com" or host.endswith(".twimg.com")
        ):
            return direct
    except Exception:
        return None
    return None


def _parse_resolution_height(text: str) -> int | None:
    match = _RESOLUTION_RE.search(text or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _parse_duration_seconds(scope: Tag | BeautifulSoup) -> float:
    for p_tag in scope.find_all("p"):
        if p_tag.find("a") is not None:
            continue
        match = _DURATION_RE.match(p_tag.get_text(strip=True))
        if not match:
            continue
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2))
        seconds = int(match.group(3))
        return float(hours * 3600 + minutes * 60 + seconds)
    return 0.0


def _format_duration_cn(seconds: float) -> str:
    total_sec = max(int(round(seconds)), 0)
    hours, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}小时{mins}分{secs:02d}秒"
    if mins > 0:
        return f"{mins}分{secs:02d}秒" if secs else f"{mins}分钟"
    return f"{secs}秒"


def _format_trim_notice(
    *,
    reason: str,
    limit_mb: int,
    actual_trim_mb: float,
    source_size_mb: float | None = None,
    source_duration: float = 0.0,
    kept_duration: float | None = None,
) -> str:
    """按哈基米人设生成 X 视频截断说明（短句、无 emoji、无括号动作、无摘要）。"""
    detail_parts: list[str] = []
    if source_size_mb is not None:
        detail_parts.append(f"约 {source_size_mb:.1f} MB")
    if source_duration > 0:
        detail_parts.append(f"全长 {_format_duration_cn(source_duration)}")
    detail = f"{'，'.join(detail_parts)}，" if detail_parts else ""

    if reason == "no_720p":
        head = f"唔，这个视频没有 720p 档位，原画{detail}超过了 {limit_mb} MB 的上限啦。"
    elif reason == "720p_still_over":
        sep = " " if detail else ""
        head = f"唔，这个视频的 720p{sep}{detail}还是超过了 {limit_mb} MB 的上限啦。"
    else:
        sep = " " if detail else ""
        head = f"唔，这个视频的 720p{sep}{detail}超过了 {limit_mb} MB 的上限啦。"

    if kept_duration is not None and kept_duration > 0:
        tail = f"本咪在 {limit_mb} MB 内截了前面 {_format_duration_cn(kept_duration)} 出来，约 {actual_trim_mb:.1f} MB 呢。"
    else:
        tail = f"本咪在 {limit_mb} MB 内截了前面一段出来，约 {actual_trim_mb:.1f} MB 呢。"
    return head + tail


class TwitterParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="twitter", display_name="推特")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.twitter
        self.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://xdown.app",
                "Referer": "https://xdown.app/",
            }
        )
        self.xdown_url = "https://xdown.app/api/ajaxSearch"
        self.cookiejar = CookieJar(config, self.mycfg, domain="xdown.app")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str

    async def _req_xdown_api(self, url: str) -> dict[str, Any]:
        async with self.session.post(
            url=self.xdown_url,
            data={"q": url, "lang": "zh-cn"},
            headers=self.headers,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"xdown API {resp.status} {resp.reason}")
            return await resp.json()

    @handle(
        "x.com",
        r"https?://x\.com/[0-9-a-zA-Z_]{1,20}/status/([0-9]+)(?:/video/([0-9]+))?",
    )
    async def _parse(self, searched: re.Match[str]) -> ParseResult:
        tweet_id = searched.group(1)
        video_num = (
            searched.group(2) if searched.lastindex and searched.lastindex >= 2 else None
        )
        video_index = max(int(video_num) - 1, 0) if video_num else 0
        status_url = _VIDEO_INDEX_SUFFIX_RE.sub("", searched.group(0))

        resp = await self._req_xdown_api(status_url)
        if resp.get("status") != "ok":
            raise ParseException("解析失败")

        html_content = resp.get("data")
        if html_content is None:
            raise ParseException("解析失败, 数据为空")

        return self.parse_twitter_html(
            html_content,
            tweet_id=tweet_id,
            video_index=video_index,
        )

    @staticmethod
    def _extract_video_candidates(
        scope: Tag | BeautifulSoup,
    ) -> tuple[list[TwitterVideoCandidate], list[str], list[str]]:
        video_candidates: list[TwitterVideoCandidate] = []
        seen_video_keys: set[str] = set()
        images_urls: list[str] = []
        dynamic_urls: list[str] = []

        tw_button_tags = scope.find_all("a", class_="tw-button-dl")
        abutton_tags = scope.find_all("a", class_="abutton")
        for tag in chain(tw_button_tags, abutton_tags):
            if not isinstance(tag, Tag):
                continue
            href = tag.get("href")
            if href is None:
                continue
            href_str = str(href).strip()
            if not href_str or href_str == "#":
                continue

            text = tag.get_text(strip=True)
            if "下载 MP4" in text:
                direct_url = _extract_direct_twimg_url(href_str)
                dedup_key = direct_url or href_str
                if dedup_key in seen_video_keys:
                    continue
                seen_video_keys.add(dedup_key)
                video_candidates.append(
                    TwitterVideoCandidate(
                        url=href_str,
                        label=text,
                        height=_parse_resolution_height(text),
                        direct_url=direct_url,
                    )
                )
            elif "下载图片" in text:
                images_urls.append(href_str)
            elif "下载 gif" in text:
                dynamic_urls.append(href_str)

        return video_candidates, images_urls, dynamic_urls

    @staticmethod
    def _pick_candidates(
        candidates: list[TwitterVideoCandidate],
    ) -> tuple[TwitterVideoCandidate, TwitterVideoCandidate | None]:
        if any(c.height is not None for c in candidates):
            best = max(candidates, key=lambda c: c.height or 0)
        else:
            best = candidates[0]

        cand_720 = next((c for c in candidates if c.height == 720), None)
        if cand_720 is not None and (
            cand_720.url == best.url
            or (cand_720.direct_url and cand_720.direct_url == best.direct_url)
        ):
            cand_720 = None
        return best, cand_720

    def _cache_stem(
        self,
        candidate: TwitterVideoCandidate,
        *,
        tweet_id: str | None,
        video_index: int,
    ) -> str:
        res_tag = f"{candidate.height}p" if candidate.height else "best"
        if tweet_id:
            return f"twitter_{tweet_id}_v{video_index + 1}_{res_tag}"
        stable_key = candidate.direct_url or candidate.url
        digest = hashlib.sha256(stable_key.encode()).hexdigest()[:16]
        return f"twitter_{digest}_{res_tag}"

    @staticmethod
    def _write_text_atomic(path: Path, text: str) -> None:
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_text(text, encoding="utf-8")
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)

    @staticmethod
    async def _run_subprocess(cmd: list[str], timeout: float) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
            raise
        return int(proc.returncode or 0), stderr.decode("utf-8", errors="ignore").strip()

    async def _probe_duration_seconds(self, path: Path) -> float | None:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
        try:
            dur, _ = await asyncio.wait_for(
                self._probe_stdout(cmd), timeout=_FFPROBE_TIMEOUT_SECONDS
            )
            if dur is not None and dur > 0:
                return dur
        except Exception:
            return None
        return None

    @staticmethod
    async def _probe_stdout(cmd: list[str]) -> tuple[float | None, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await proc.communicate()
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
            raise
        if proc.returncode != 0:
            return None, stderr.decode("utf-8", errors="ignore").strip()
        raw = stdout.decode("utf-8", errors="ignore").strip()
        try:
            return float(raw), ""
        except ValueError:
            return None, raw

    def _build_ffmpeg_trim_cmd(
        self,
        source: str,
        output_path: Path,
        *,
        target_bytes: int,
        duration_limit: float | None = None,
        is_remote: bool = False,
    ) -> list[str]:
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        if is_remote:
            user_agent = self.headers.get("User-Agent")
            if user_agent:
                cmd.extend(["-user_agent", user_agent])
            if self.proxy:
                cmd.extend(["-http_proxy", self.proxy])
        cmd.extend(["-i", source])
        if duration_limit is not None and duration_limit > 0:
            cmd.extend(["-t", f"{duration_limit:.2f}"])
        cmd.extend(
            [
                "-c",
                "copy",
                "-fs",
                str(max(target_bytes, 1)),
                "-movflags",
                "+faststart",
                str(output_path),
            ]
        )
        return cmd

    async def _trim_to_size(
        self,
        candidate: TwitterVideoCandidate,
        out_path: Path,
        max_bytes: int,
    ) -> tuple[Path, float, float | None]:
        urls = [candidate.url]
        if candidate.direct_url and candidate.direct_url != candidate.url:
            urls.append(candidate.direct_url)

        timeout = float(max(getattr(self.cfg, "download_timeout", 280), 30))
        target_bytes = max(int(max_bytes * _TRIM_TARGET_RATIO), 1)
        tmp_out = out_path.with_name(
            f".{out_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.mp4"
        )
        retrim_tmp = out_path.with_name(
            f".{out_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.retrim.mp4"
        )
        last_error = "ffmpeg 截断失败"

        try:
            for src_url in urls:
                await safe_unlink(tmp_out)
                await safe_unlink(retrim_tmp)
                cmd = self._build_ffmpeg_trim_cmd(
                    src_url,
                    tmp_out,
                    target_bytes=target_bytes,
                    is_remote=src_url.startswith(("http://", "https://")),
                )
                try:
                    rc, stderr = await self._run_subprocess(cmd, timeout=timeout)
                except asyncio.TimeoutError:
                    last_error = f"ffmpeg 截断超时 ({timeout:.0f}s)"
                    logger.warning(f"[twitter] {last_error}")
                    continue
                except FileNotFoundError as exc:
                    raise RuntimeError("ffmpeg 未安装或无法找到可执行文件") from exc

                if rc != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
                    last_error = (
                        sanitize_error_message(stderr) if stderr else f"ffmpeg rc={rc}"
                    )
                    logger.warning(f"[twitter] ffmpeg 截断尝试失败: {last_error}")
                    continue

                cur_path = tmp_out
                cur_size = cur_path.stat().st_size
                kept_duration = await self._probe_duration_seconds(cur_path)

                if cur_size > max_bytes:
                    for ratio in _RETRIM_RATIOS:
                        retrim_target = max(int(max_bytes * ratio), 1)
                        scaled_dur = (
                            kept_duration * ((max_bytes * ratio) / cur_size)
                            if kept_duration and kept_duration > 0
                            else None
                        )
                        if scaled_dur is not None and scaled_dur < 1.0:
                            scaled_dur = 1.0
                        await safe_unlink(retrim_tmp)
                        retrim_cmd = self._build_ffmpeg_trim_cmd(
                            str(cur_path),
                            retrim_tmp,
                            target_bytes=retrim_target,
                            duration_limit=scaled_dur,
                            is_remote=False,
                        )
                        rrc, rerr = await self._run_subprocess(
                            retrim_cmd, timeout=min(timeout, 60.0)
                        )
                        if (
                            rrc != 0
                            or not retrim_tmp.exists()
                            or retrim_tmp.stat().st_size == 0
                        ):
                            last_error = (
                                sanitize_error_message(rerr)
                                if rerr
                                else f"retrim rc={rrc}"
                            )
                            logger.warning(f"[twitter] 二次截断失败: {last_error}")
                            break
                        await asyncio.to_thread(os.replace, retrim_tmp, tmp_out)
                        cur_path = tmp_out
                        cur_size = cur_path.stat().st_size
                        kept_duration = await self._probe_duration_seconds(cur_path)
                        if cur_size <= max_bytes:
                            break

                if cur_size <= max_bytes:
                    await asyncio.to_thread(os.replace, cur_path, out_path)
                    return out_path, cur_size / 1024 / 1024, kept_duration

                last_error = f"截断后仍超过上限 ({cur_size / 1024 / 1024:.2f} MB)"
                logger.warning(f"[twitter] {last_error}")

            raise RuntimeError(last_error)
        finally:
            await safe_unlink(tmp_out)
            await safe_unlink(retrim_tmp)

    async def _download_candidate(
        self,
        candidate: TwitterVideoCandidate,
        file_name: str,
        max_bytes: int,
    ) -> Path:
        file_path = self.cfg.cache_dir / file_name
        if file_path.exists():
            if 0 < file_path.stat().st_size <= max_bytes:
                return file_path
            await safe_unlink(file_path)

        return await self.downloader.streamd(
            candidate.url,
            file_name=file_name,
            headers=self.headers,
            proxy=self.proxy,
        )

    async def _download_video_with_fallback(
        self,
        candidates: list[TwitterVideoCandidate],
        *,
        tweet_id: str | None,
        video_index: int,
        source_duration: float,
        set_notice: Callable[[str], None],
    ) -> Path:
        limit_mb = int(self.cfg.source_max_size)
        max_bytes = limit_mb * 1024 * 1024
        best, cand_720 = self._pick_candidates(candidates)
        source_size_mb: float | None = None

        best_name = (
            f"{self._cache_stem(best, tweet_id=tweet_id, video_index=video_index)}.mp4"
        )
        try:
            return await self._download_candidate(best, best_name, max_bytes)
        except SizeLimitException as best_exc:
            source_size_mb = best_exc.actual_size_mb
            if source_size_mb is not None:
                logger.info(
                    f"[twitter] 原画质 ({best.height or 'best'}) 超过 {limit_mb} MB ({source_size_mb:.2f} MB)"
                )
            else:
                logger.info(
                    f"[twitter] 原画质 ({best.height or 'best'}) 超过 {limit_mb} MB"
                )

        # 1. 若存在独立的 720p 档位，优先下载 720p 完整视频
        trim_target = best
        trim_reason = "720p_over" if best.height == 720 else "no_720p"

        if cand_720 is not None:
            name_720 = (
                f"{self._cache_stem(cand_720, tweet_id=tweet_id, video_index=video_index)}.mp4"
            )
            try:
                path_720 = await self._download_candidate(cand_720, name_720, max_bytes)
                logger.info(f"[twitter] 已自动切换下载 720p 完整视频: {path_720.name}")
                return path_720
            except SizeLimitException as exc_720:
                source_size_mb = exc_720.actual_size_mb
                logger.info(f"[twitter] 720p 仍超过 {limit_mb} MB，准备截断处理")
                trim_target = cand_720
                trim_reason = "720p_still_over"

        # 2. 无 720p 或 720p 仍超限时，使用 ffmpeg 截断到指定大小内并附说明
        trim_name = (
            f"{self._cache_stem(trim_target, tweet_id=tweet_id, video_index=video_index)}"
            f"_trim{limit_mb}m.mp4"
        )
        trim_path = self.cfg.cache_dir / trim_name
        notice_path = trim_path.with_suffix(".notice.txt")

        if trim_path.exists() and 0 < trim_path.stat().st_size <= max_bytes:
            cached_mb = trim_path.stat().st_size / 1024 / 1024
            if notice_path.exists():
                notice = notice_path.read_text(encoding="utf-8").strip()
            else:
                kept_dur = await self._probe_duration_seconds(trim_path)
                notice = _format_trim_notice(
                    reason=trim_reason,
                    limit_mb=limit_mb,
                    actual_trim_mb=cached_mb,
                    source_size_mb=source_size_mb,
                    source_duration=source_duration,
                    kept_duration=kept_dur,
                )
            set_notice(notice)
            return trim_path

        await safe_unlink(trim_path)
        await safe_unlink(notice_path)

        try:
            final_path, actual_trim_mb, kept_duration = await self._trim_to_size(
                trim_target, trim_path, max_bytes
            )
        except Exception as trim_err:
            logger.warning(
                f"[twitter] 视频截断失败: {sanitize_error_message(str(trim_err))}"
            )
            raise SizeLimitException(
                actual_size_mb=source_size_mb,
                max_size_mb=limit_mb,
            ) from trim_err

        notice = _format_trim_notice(
            reason=trim_reason,
            limit_mb=limit_mb,
            actual_trim_mb=actual_trim_mb,
            source_size_mb=source_size_mb,
            source_duration=source_duration,
            kept_duration=kept_duration,
        )
        await asyncio.to_thread(self._write_text_atomic, notice_path, notice)
        set_notice(notice)
        logger.info(
            f"[twitter] 视频已截断保存: {final_path.name} ({actual_trim_mb:.2f} MB)"
        )
        return final_path

    def parse_twitter_html(
        self,
        html_content: str,
        *,
        tweet_id: str | None = None,
        video_index: int = 0,
    ) -> ParseResult:
        """解析 Twitter HTML 内容"""
        soup = BeautifulSoup(html_content, "html.parser")
        video_blocks = soup.find_all("div", class_="tw-video")

        if video_blocks:
            idx = video_index if 0 <= video_index < len(video_blocks) else 0
            scope: Tag | BeautifulSoup = video_blocks[idx]
        else:
            idx = 0
            scope = soup

        title = None
        cover_url = None
        duration_seconds = _parse_duration_seconds(scope)

        # 1. 提取缩略图链接
        thumb_tag = scope.find("img") or soup.find("img")
        if isinstance(thumb_tag, Tag):
            if cover := thumb_tag.get("src"):
                cover_url = str(cover)

        # 2. 提取下载链接
        video_candidates, images_urls, dynamic_urls = self._extract_video_candidates(
            scope
        )

        # 3. 提取标题
        title_tag = scope.find("h3") or soup.find("h3")
        if title_tag:
            title = title_tag.get_text(strip=True)

        contents = []

        # 添加视频内容（超限优先切 720p，无 720p 或 720p 仍超限则截断并附说明）
        if video_candidates:
            if should_skip_video_download():
                contents.append(
                    self.create_video_content_by_task(
                        create_skipped_video_task("skip_twitter_video"),
                        cover_url,
                        duration=duration_seconds,
                    )
                )
            else:
                holder: dict[str, VideoContent] = {}

                def _set_notice(text: str) -> None:
                    vc = holder.get("content")
                    if vc is not None:
                        vc.notice = text

                task = asyncio.create_task(
                    self._download_video_with_fallback(
                        video_candidates,
                        tweet_id=tweet_id,
                        video_index=idx,
                        source_duration=duration_seconds,
                        set_notice=_set_notice,
                    ),
                    name=f"twitter_video | {tweet_id or 'unknown'} | v{idx + 1}",
                )
                vc = self.create_video_content_by_task(
                    task,
                    cover_url,
                    duration=duration_seconds,
                )
                holder["content"] = vc
                contents.append(vc)

        # 添加图片内容
        if images_urls:
            contents.extend(self.create_image_contents(images_urls))

        # 添加动态内容
        if dynamic_urls:
            contents.extend(self.create_dynamic_contents(dynamic_urls))

        return self.result(
            title=title,
            author=self.create_author("无用户名"),
            contents=contents,
        )
