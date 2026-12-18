import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse, urlsplit, urlunsplit

from astrbot.api import logger

K = TypeVar("K")
V = TypeVar("V")


class LimitedSizeDict(OrderedDict[K, V]):
    """
    定长字典
    """

    def __init__(self, *args, max_size=20, **kwargs):
        self.max_size = max_size
        super().__init__(*args, **kwargs)

    def __setitem__(self, key: K, value: V):
        super().__setitem__(key, value)
        if len(self) > self.max_size:
            self.popitem(last=False)  # 移除最早添加的项


async def safe_unlink(path: Path):
    """
    安全删除文件
    """
    try:
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except Exception:
        logger.warning(f"删除 {path} 失败")


async def exec_ffmpeg_cmd(cmd: list[str]) -> None:
    """执行命令

    Args:
        cmd (list[str]): 命令序列
    """
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await process.communicate()
        return_code = process.returncode
    except FileNotFoundError:
        raise RuntimeError("ffmpeg 未安装或无法找到可执行文件")

    if return_code != 0:
        error_msg = stderr.decode().strip()
        raise RuntimeError(f"ffmpeg 执行失败: {error_msg}")


async def merge_av(
    *,
    v_path: Path,
    a_path: Path,
    output_path: Path,
) -> None:
    """合并视频和音频

    Args:
        v_path (Path): 视频文件路径
        a_path (Path): 音频文件路径
        output_path (Path): 输出文件路径
    """
    target_path = output_path
    if output_path in (v_path, a_path):
        output_path = output_path.with_name(
            f"{output_path.stem}_merged{output_path.suffix}"
        )
    logger.info(f"Merging {v_path.name} and {a_path.name} to {output_path.name}")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(v_path),
        "-i",
        str(a_path),
        "-c",
        "copy",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        str(output_path),
    ]

    await exec_ffmpeg_cmd(cmd)
    if output_path != target_path:
        await safe_unlink(target_path)
        await asyncio.to_thread(output_path.replace, target_path)
        output_path = target_path
    cleanup = [p for p in (v_path, a_path) if p != output_path]
    await asyncio.gather(*(safe_unlink(p) for p in cleanup))
    logger.info(f"Merged {output_path.name}, {fmt_size(output_path)}")


async def merge_av_h264(
    *,
    v_path: Path,
    a_path: Path,
    output_path: Path,
) -> None:
    """合并视频和音频，并使用 H.264 编码

    Args:
        v_path (Path): 视频文件路径
        a_path (Path): 音频文件路径
        output_path (Path): 输出文件路径
    """
    logger.info(
        f"Merging {v_path.name} and {a_path.name} to {output_path.name} with H.264"
    )

    # 修改命令以确保视频使用 H.264 编码
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(v_path),
        "-i",
        str(a_path),
        "-c:v",
        "libx264",  # 明确指定使用 H.264 编码
        "-preset",
        "medium",  # 编码速度和质量的平衡
        "-crf",
        "23",  # 质量因子，值越低质量越高
        "-c:a",
        "aac",  # 音频使用 AAC 编码
        "-b:a",
        "128k",  # 音频比特率
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        str(output_path),
    ]

    await exec_ffmpeg_cmd(cmd)
    await asyncio.gather(safe_unlink(v_path), safe_unlink(a_path))
    logger.info(f"Merged {output_path.name} with H.264, {fmt_size(output_path)}")


async def encode_video_to_h264(video_path: Path) -> Path:
    """将视频重新编码到 h264

    Args:
        video_path (Path): 视频路径

    Returns:
        Path: 编码后的视频路径
    """
    output_path = video_path.with_name(f"{video_path.stem}_h264{video_path.suffix}")
    if output_path.exists():
        return output_path
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "23",
        str(output_path),
    ]
    await exec_ffmpeg_cmd(cmd)
    logger.info(f"视频重新编码为 H.264 成功: {output_path}, {fmt_size(output_path)}")
    await safe_unlink(video_path)
    return output_path


def fmt_size(file_path: Path) -> str:
    """格式化文件大小

    Args:
        file_path (Path): 文件路径
    """
    return f"大小: {file_path.stat().st_size / 1024 / 1024:.2f} MB"


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """根据 url 生成文件名

    Args:
        url (str): url
        default_suffix (str): 默认后缀. Defaults to "".

    Returns:
        str: 文件名
    """
    # 根据 url 获取文件后缀
    path = Path(urlparse(url).path)
    suffix = path.suffix if path.suffix else default_suffix
    # 将原获取 url 的 md5 值修改为获取 sha256值
    url_hash = hashlib.sha256(url.encode()).hexdigest()[:16]
    file_name = f"{url_hash}{suffix}"
    return file_name


def extract_json_url(data: dict | str) -> str | None:
    """处理 JSON 类型的消息段，提取 URL

    Args:
        data: JSON 类型的消息字典

    Returns:
        Optional[str]: 提取的 URL, 如果提取失败则返回 None
    """
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return None

    if not isinstance(data, dict):
        return None

    meta: dict[str, Any] | None = data.get("meta")
    if not meta:
        return None

    for key1, key2 in (
        ("music", "musicUrl"),
        ("detail_1", "qqdocurl"),
        ("news", "jumpUrl"),
        ("music", "jumpUrl"),
    ):
        if url := meta.get(key1, {}).get(key2):
            return url
    return None

_TOKEN_RE = re.compile(r"[^\s<>，。！？、；：）］｝」』”’【】《》]+")
_HOST_OR_IP_HEAD_RE = re.compile(
    r"^(?:[^/@\s]+@)?(?:[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?:\d{1,3}\.){3}\d{1,3}|\[[0-9A-Fa-f:.]+\])(?::\d+)?(?:/.*)?$"
)
_KEY_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{"}
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")


def _first_query_or_frag(text: str) -> int:
    end = len(text)
    for sep in ("?", "#"):
        pos = text.find(sep)
        if pos != -1 and pos < end:
            end = pos
    return end


def _has_malformed_userinfo(head: str) -> bool:
    authority = head.split("/", 1)[0]
    if "@" not in authority:
        return False
    userinfo, host = authority.rsplit("@", 1)
    if ":" in userinfo and ("[" in host or "]" in host):
        return True
    return False


def strip_url_sensitive_parts(raw_url: str) -> str:
    """移除 URL 中的 userinfo、query 与 fragment；畸形 URL 返回占位符。"""
    if not raw_url:
        return raw_url
    head = raw_url[: _first_query_or_frag(raw_url)]
    has_scheme = "://" in head
    added_slashes = False
    candidate = raw_url
    if not has_scheme and not head.startswith("/"):
        if _HOST_OR_IP_HEAD_RE.match(head):
            candidate = f"//{candidate}"
            added_slashes = True
        elif _has_malformed_userinfo(head):
            return "<redacted-url>"
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return "<redacted-url>"
    if not parts.query and not parts.fragment and "@" not in parts.netloc:
        return raw_url
    netloc = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else parts.netloc
    cleaned = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    if added_slashes and cleaned.startswith("//"):
        return cleaned[2:]
    return cleaned


def _strip_unmatched_closing_brackets(text: str) -> tuple[str, str]:
    suffix = ""
    while text:
        opener = _BRACKET_PAIRS.get(text[-1])
        if opener and text.count(text[-1]) > text.count(opener):
            suffix = text[-1] + suffix
            text = text[:-1]
            continue
        break
    return text, suffix


def _find_outer_scheme_start(head: str) -> int:
    """仅在首个 ?/# 之前定位最外层 scheme:// 起始下标，O(N) 无回溯。"""
    sep = head.find("://")
    if sep <= 0:
        return -1
    start = sep
    while start > 0 and head[start - 1] in _SCHEME_CHARS:
        start -= 1
    if start < sep and head[start].isascii() and head[start].isalpha():
        return start
    return -1


def sanitize_error_message(message: str) -> str:
    """对异常或日志文本中的 URL（含嵌套/无 scheme/IP/相对路径/含引号/畸形 URL）去参脱敏。"""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        prefix = ""
        suffix = ""
        core = token

        while core and core[0] in "([{":
            prefix += core[0]
            core = core[1:]

        while core:
            if core[-1] in ".,;:!?":
                suffix = core[-1] + suffix
                core = core[:-1]
                continue
            opener = _BRACKET_PAIRS.get(core[-1])
            if opener and core.count(core[-1]) > core.count(opener):
                suffix = core[-1] + suffix
                core = core[:-1]
                continue
            break

        # 仅剥离成对或前置的外层引号，避免截断 URL 查询值内的撇号（如 O'Neil）
        while core and core[0] in "'\"":
            quote = core[0]
            prefix += quote
            core = core[1:]
            if core.endswith(quote):
                suffix = quote + suffix
                core = core[:-1]
            core, extra = _strip_unmatched_closing_brackets(core)
            suffix = extra + suffix

        if not core:
            return token

        head_end = _first_query_or_frag(core)
        head = core[:head_end]
        tail = core[head_end:]

        # 处理 key=value 或 key='value' 前缀（仅在 ?/# 之前）
        if "://" not in head and not head.startswith("/"):
            eq_idx = head.find("=")
            if eq_idx > 0 and _KEY_ASSIGN_RE.match(head[:eq_idx]):
                prefix += core[: eq_idx + 1]
                core = core[eq_idx + 1 :]
                while core and core[0] in "'\"":
                    quote = core[0]
                    prefix += quote
                    core = core[1:]
                    if core.endswith(quote):
                        suffix = quote + suffix
                        core = core[:-1]
                if not core:
                    return token
                head_end = _first_query_or_frag(core)
                head = core[:head_end]
                tail = core[head_end:]

        scheme_start = _find_outer_scheme_start(head)
        if scheme_start != -1:
            if scheme_start > 0:
                prefix += core[:scheme_start]
                core = core[scheme_start:]
                core, extra = _strip_unmatched_closing_brackets(core)
                suffix = extra + suffix
                if prefix and prefix[-1] in "'\"" and core.endswith(prefix[-1]):
                    suffix = prefix[-1] + suffix
                    core = core[:-1]
                if core and core[-1] in ".,;:!?":
                    while core and core[-1] in ".,;:!?":
                        suffix = core[-1] + suffix
                        core = core[:-1]
        elif (
            head.startswith("//")
            or (head.startswith("/") and bool(tail))
            or _has_malformed_userinfo(head)
            or (_HOST_OR_IP_HEAD_RE.match(head) and ("/" in head or bool(tail)))
            or (tail.startswith("?") and "=" in tail[1:])
        ):
            pass
        else:
            return token

        return f"{prefix}{strip_url_sensitive_parts(core)}{suffix}"

    cleaned = _TOKEN_RE.sub(_replace, message).strip()
    return cleaned or "未知解析错误"
