from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass
import hashlib
import html
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

try:
    from PIL import Image as PILImage
except ImportError:  # pragma: no cover - PIL is installed in AstrBot container
    PILImage = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore[assignment]


BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
WIKIMEDIA_USER_AGENT = "HajimiBot/1.0 (AstrBot image helper; non-commercial chat bot)"

MAX_IMAGE_DOWNLOAD_BYTES = 12 * 1024 * 1024
MAX_DIRECT_KEEP_BYTES = 6 * 1024 * 1024
MAX_HTML_DOWNLOAD_BYTES = 2 * 1024 * 1024
MAX_IMAGE_DIMENSION = 2048
MAX_DIRECT_KEEP_DIMENSION = 2560
MIN_HD_SHORT_SIDE = 340
MIN_HD_LONG_SIDE = 500
MIN_FALLBACK_DIM = 220
MIN_DIRECT_IMAGE_DIM = 64
MAX_REDIRECTS = 5

_SKIP_EXTENSIONS = (".svg", ".ico", ".cur", ".woff", ".woff2", ".css", ".js", ".mp4", ".webm")
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".jfif")
_NOISY_IMG_KEYWORDS = (
    "avatar",
    "favicon",
    "logo",
    "sprite",
    "badge",
    "emoji",
    "smiley",
    "loading",
    "placeholder",
    "icon_",
    "/icons/",
    "1x1",
    "spacer",
    "qrcode",
)
_NOISY_WIKI_KEYWORDS = (
    "头像",
    "图标",
    "技能",
    "道具",
    "材料",
    "印章",
    "徽章",
    "表情",
    "icon",
    "ui_",
    "thumb",
)
_LOW_QUALITY_GUIDE_DOMAINS = (
    "9game.cn",
    "ali213.net",
    "3dmgame.com",
    "gamersky.com",
    "shouji.com.cn",
    "yxdown.com",
    "downza.cn",
    "paopaoche.net",
    "18183.com",
    "duowan.com",
    "25pp.com",
    "candou.com",
    "gamedog.cn",
)
_GUIDE_NOISE_TITLE_WORDS = (
    "邀约对话",
    "选择推荐",
    "怎么获得",
    "获取教程",
    "攻略",
    "材料表",
    "专精材料",
    "培养指南",
    "配队推荐",
    "原型和元素考据",
    "元素考据",
    "考据",
    "一图流",
    "兑换码",
)
_PORTRAIT_INTENT_WORDS = ("立绘", "皮肤", "新皮", "新皮肤", "旗袍", "时装", "建模", "角色", "壁纸", "原画")
_GENERIC_QUERY_WORDS = frozenset(
    {
        "图片",
        "照片",
        "立绘",
        "官方立绘",
        "高清",
        "原图",
        "壁纸",
        "截图",
        "官方",
        "官方图",
        "皮肤",
        "新皮肤",
        "新皮",
        "发一下",
        "来个图",
        "找图",
        "搜图",
        "image",
        "img",
        "pic",
        "picture",
        "photo",
        "art",
        "artwork",
    }
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]+")
_BILI_RESIZE_SUFFIX_RE = re.compile(r"@[^/?#]+$")

_WIKI_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...], str, str], ...] = (
    (("明日方舟", "方舟", "prts"), ("终末地", "endfield"), "prts.wiki", "https://prts.wiki/api.php"),
    (("终末地", "endfield"), (), "biligame_zmd", "https://wiki.biligame.com/zmd/api.php"),
    (("绝区零", "zzz"), (), "biligame_zzz", "https://wiki.biligame.com/zzz/api.php"),
    (("星穹铁道", "崩铁", "星铁", "hsr"), (), "biligame_sr", "https://wiki.biligame.com/sr/api.php"),
    (("鸣潮", "wuwa"), (), "biligame_mc", "https://wiki.biligame.com/mc/api.php"),
    (("原神", "genshin"), (), "biligame_ys", "https://wiki.biligame.com/ys/api.php"),
)
_WIKI_SOURCE_NAMES = frozenset(r[2] for r in _WIKI_RULES)

_DOMAIN_REFERERS: tuple[tuple[str, str], ...] = (
    ("hdslb.com", "https://www.bilibili.com/"),
    ("biliimg.com", "https://www.bilibili.com/"),
    ("biligame.com", "https://wiki.biligame.com/"),
    ("sinaimg.cn", "https://weibo.com/"),
    ("weibo.cn", "https://weibo.com/"),
    ("weibo.com", "https://weibo.com/"),
    ("baidu.com", "https://image.baidu.com/"),
    ("bdstatic.com", "https://image.baidu.com/"),
    ("bcebos.com", "https://image.baidu.com/"),
    ("prts.wiki", "https://prts.wiki/"),
    ("nga.178.com", "https://bbs.nga.cn/"),
    ("ngabbs.com", "https://bbs.nga.cn/"),
    ("ngacn.cc", "https://bbs.nga.cn/"),
    ("pximg.net", "https://www.pixiv.net/"),
    ("huabanimg.com", "https://huaban.com/"),
    ("lofter.com", "https://www.lofter.com/"),
    ("126.net", "https://www.lofter.com/"),
    ("qhimg.com", "https://image.so.com/"),
    ("so.com", "https://image.so.com/"),
    ("tapimg.com", "https://www.taptap.cn/"),
)


@dataclass(frozen=True)
class ImageCandidate:
    url: str
    fallback_url: str = ""
    title: str = ""
    source_url: str = ""
    source_name: str = ""
    width: int = 0
    height: int = 0
    is_og_image: bool = False


@dataclass(frozen=True)
class FetchedImage:
    path: str
    title: str
    source_host: str
    source_name: str
    width: int
    height: int
    ext: str
    original_url: str
    mime_type: str = "image/jpeg"


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and not _is_public_ip(str(mapped)):
        return False
    return True


def validate_public_http_url(
    url: str,
    *,
    resolver: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Validate that url is an http(s) URL pointing strictly to public IP(s)."""
    raw = str(url or "").strip()
    if not raw:
        return False, "empty_url"
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return False, "invalid_url"
    if parsed.scheme not in ("http", "https"):
        return False, f"unsupported_scheme:{parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "missing_host"
    if host in ("localhost", "localhost.localdomain") or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        return False, "blocked_host"

    try:
        ipaddress.ip_address(host)
        if not _is_public_ip(host):
            return False, "private_ip"
        return True, ""
    except ValueError:
        pass

    if "." not in host:
        return False, "single_label_host"

    resolve_fn = resolver or socket.getaddrinfo
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = resolve_fn(host, port, type=socket.SOCK_STREAM)
    except Exception:
        return False, "dns_failed"
    if not infos:
        return False, "dns_empty"

    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0] if sockaddr else ""
        if not _is_public_ip(ip_str):
            return False, f"resolved_non_public_ip:{ip_str}"
    return True, ""


def infer_referer(url: str, source_url: str = "") -> str:
    """Pick a safe Referer header to maximize compatibility with hotlink-protected CDNs."""
    if source_url:
        try:
            sp = urllib.parse.urlsplit(source_url)
            if sp.scheme in ("http", "https") and sp.netloc:
                return f"{sp.scheme}://{sp.netloc}/"
        except Exception:
            pass
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        for suffix, ref in _DOMAIN_REFERERS:
            if host == suffix or host.endswith("." + suffix):
                return ref
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/"
    except Exception:
        pass
    return "https://www.bilibili.com/"


def normalize_bilibili_image_url(raw_url: str) -> str:
    """Normalize protocol-relative hdslb URLs and strip thumbnail resize suffixes for full-res."""
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    try:
        parsed = urllib.parse.urlsplit(u)
        host = (parsed.hostname or "").lower()
        if host.endswith("hdslb.com") and "@" in parsed.path:
            clean_path = _BILI_RESIZE_SUFFIX_RE.sub("", parsed.path)
            u = urllib.parse.urlunsplit(
                (parsed.scheme or "https", parsed.netloc, clean_path, "", "")
            )
    except Exception:
        pass
    return u


def _clean_text(text: Any) -> str:
    cleaned = _HTML_TAG_RE.sub("", str(text or ""))
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_query_tokens(query: str) -> list[str]:
    raw_tokens = _TOKEN_RE.findall(str(query or "").lower())
    out: list[str] = []
    for tok in raw_tokens:
        if tok in _GENERIC_QUERY_WORDS or len(tok) < 1:
            continue
        out.append(tok)
        if len(tok) >= 4 and all("\u4e00" <= ch <= "\u9fff" for ch in tok):
            for i in range(0, len(tok) - 1):
                bg = tok[i : i + 2]
                if bg not in _GENERIC_QUERY_WORDS:
                    out.append(bg)
    seen: set[str] = set()
    uniq: list[str] = []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _looks_like_bad_image_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw or raw.startswith("data:"):
        return True
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return True
    path_lower = (parsed.path or "").lower()
    if any(path_lower.endswith(ext) for ext in _SKIP_EXTENSIONS):
        return True
    low = raw.lower()
    if any(bad in low for bad in _NOISY_IMG_KEYWORDS):
        return True
    return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, resolver: Callable[..., Any] | None = None):
        super().__init__()
        self._resolver = resolver
        self._redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirect_count += 1
        if self._redirect_count > MAX_REDIRECTS:
            raise urllib.error.HTTPError(
                newurl, code, "Too many redirects", headers, fp
            )
        ok, reason = validate_public_http_url(newurl, resolver=self._resolver)
        if not ok:
            raise ValueError(f"Blocked redirect URL ({reason})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_get_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    max_bytes: int = MAX_IMAGE_DOWNLOAD_BYTES,
    resolver: Callable[..., Any] | None = None,
) -> tuple[int, str, str, bytes]:
    """Perform SSRF-safe HTTP GET with streaming size cap."""
    ok, reason = validate_public_http_url(url, resolver=resolver)
    if not ok:
        raise ValueError(f"Blocked URL ({reason})")

    req_headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if headers:
        req_headers.update(headers)

    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(resolver=resolver),
        urllib.request.HTTPSHandler(context=ctx),
    )
    req = urllib.request.Request(url, headers=req_headers)
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        final_url = resp.geturl() or url
        content_type = str(resp.headers.get("Content-Type", "") or "")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Response exceeds size limit ({max_bytes} bytes)")
            chunks.append(chunk)
        return status, final_url, content_type, b"".join(chunks)


def _safe_int(val: Any) -> int:
    try:
        return int(str(val).strip())
    except Exception:
        return 0


def parse_360_image_results(payload: bytes) -> list[ImageCandidate]:
    """Parse JSON response from image.so.com/j into ImageCandidate items."""
    data = json.loads(payload.decode("utf-8", "replace"), strict=False)
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[ImageCandidate] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        img_url = normalize_bilibili_image_url(str(item.get("img") or "").strip())
        thumb_url = str(item.get("thumb") or item.get("thumb_bak") or "").strip()
        if not img_url and thumb_url:
            img_url, thumb_url = thumb_url, ""
        if _looks_like_bad_image_url(img_url):
            continue
        w = _safe_int(item.get("width"))
        h = _safe_int(item.get("height"))
        if w and h and (min(w, h) < MIN_FALLBACK_DIM or max(w, h) < 360):
            continue
        out.append(
            ImageCandidate(
                url=img_url,
                fallback_url=thumb_url if not _looks_like_bad_image_url(thumb_url) else "",
                title=_clean_text(item.get("title")),
                source_url=str(item.get("link") or "").strip(),
                source_name="360_images",
                width=w,
                height=h,
            )
        )
    return out


def parse_bilibili_search_results(
    payload: bytes,
    *,
    search_type: str,
) -> list[ImageCandidate]:
    """Parse Bilibili web-interface search/type JSON (article or video) into HD ImageCandidates."""
    data = json.loads(payload.decode("utf-8", "replace"), strict=False)
    if data.get("code") != 0:
        return []
    items = (data.get("data") or {}).get("result") or []
    if not isinstance(items, list):
        return []
    out: list[ImageCandidate] = []
    source_name = f"bilibili_{search_type}"
    for item in items[:10]:
        if not isinstance(item, dict):
            continue
        title = _clean_text(item.get("title"))
        urls: list[str] = []
        if search_type == "article":
            raw_imgs = item.get("image_urls") or []
            if isinstance(raw_imgs, list):
                for u in raw_imgs[:2]:
                    nu = normalize_bilibili_image_url(str(u or ""))
                    if nu:
                        urls.append(nu)
        else:
            nu = normalize_bilibili_image_url(str(item.get("pic") or ""))
            if nu:
                urls.append(nu)

        link = str(item.get("arcurl") or "").strip() or "https://www.bilibili.com/"
        for u in urls:
            if _looks_like_bad_image_url(u):
                continue
            out.append(
                ImageCandidate(
                    url=u,
                    title=title,
                    source_url=link,
                    source_name=source_name,
                    width=1280 if search_type == "video" else 0,
                    height=720 if search_type == "video" else 0,
                )
            )
    return out


def parse_mediawiki_image_results(
    payload: bytes,
    *,
    source_name: str,
    wiki_origin: str,
) -> list[ImageCandidate]:
    """Parse MediaWiki generator=search imageinfo JSON into ImageCandidate items."""
    data = json.loads(payload.decode("utf-8", "replace"), strict=False)
    pages = (data.get("query") or {}).get("pages") or {}
    if not isinstance(pages, dict):
        return []
    out: list[ImageCandidate] = []
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        title = _clean_text(page.get("title"))
        low_title = title.lower()
        if any(bad in low_title for bad in _NOISY_WIKI_KEYWORDS):
            continue
        infos = page.get("imageinfo") or []
        if not isinstance(infos, list) or not infos:
            continue
        ii = infos[0] if isinstance(infos[0], dict) else {}
        img_url = str(ii.get("url") or "").strip()
        mime = str(ii.get("mime") or "").lower()
        if mime and not mime.startswith("image/"):
            continue
        if "svg" in mime or _looks_like_bad_image_url(img_url):
            continue
        w = _safe_int(ii.get("width"))
        h = _safe_int(ii.get("height"))
        if w and h and (min(w, h) < MIN_HD_SHORT_SIDE):
            continue
        out.append(
            ImageCandidate(
                url=img_url,
                title=title,
                source_url=wiki_origin,
                source_name=source_name,
                width=w,
                height=h,
            )
        )
    return out


def extract_images_from_html(
    html_bytes: bytes,
    base_url: str,
    *,
    source_name: str = "webpage",
) -> list[ImageCandidate]:
    """Extract og:image / twitter:image and meaningful <img> URLs from an HTML page."""
    text = html_bytes.decode("utf-8", "replace")
    candidates: list[ImageCandidate] = []
    seen: set[str] = set()

    def _add(raw_url: str, title: str = "", w: int = 0, h: int = 0, is_og: bool = False):
        u = str(raw_url or "").strip()
        if not u or u.startswith("data:"):
            return
        if u.startswith("//"):
            u = "https:" + u
        abs_u = normalize_bilibili_image_url(urllib.parse.urljoin(base_url, u))
        if abs_u in seen or _looks_like_bad_image_url(abs_u):
            return
        if w and h and (min(w, h) < MIN_FALLBACK_DIM):
            return
        seen.add(abs_u)
        candidates.append(
            ImageCandidate(
                url=abs_u,
                title=_clean_text(title),
                source_url=base_url,
                source_name=source_name,
                width=w,
                height=h,
                is_og_image=is_og,
            )
        )

    if BeautifulSoup is not None:
        soup = BeautifulSoup(text, "html.parser")
        page_title = _clean_text(soup.title.string if soup.title and soup.title.string else "")
        for prop_key, prop_val in (
            ("property", "og:image"),
            ("name", "twitter:image"),
            ("name", "twitter:image:src"),
            ("itemprop", "image"),
        ):
            for tag in soup.find_all("meta", attrs={prop_key: prop_val}):
                content = tag.get("content")
                if content:
                    _add(str(content), title=page_title, is_og=True)
        for img in soup.find_all("img"):
            raw_u = (
                img.get("data-original")
                or img.get("data-src")
                or img.get("data-actualsrc")
                or img.get("data-lazy-src")
                or img.get("src")
                or ""
            )
            alt = str(img.get("alt") or img.get("title") or page_title)
            w = _safe_int(img.get("width"))
            h = _safe_int(img.get("height"))
            _add(str(raw_u), title=alt, w=w, h=h, is_og=False)
    else:
        for m in re.finditer(
            r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)["\']',
            text,
            re.IGNORECASE,
        ):
            _add(m.group(1), is_og=True)
        for m in re.finditer(
            r'<img[^>]+(?:data-original|data-src|src)=["\']([^"\']+)["\']',
            text,
            re.IGNORECASE,
        ):
            _add(m.group(1), is_og=False)

    return candidates


def rank_candidates(
    candidates: list[ImageCandidate],
    query: str,
) -> list[ImageCandidate]:
    """Deduplicate and rank image candidates favoring official art, fresh HD sources, and relevance."""
    q_low = str(query or "").lower()
    tokens = _extract_query_tokens(query)
    wants_portrait = any(w in q_low for w in _PORTRAIT_INTENT_WORDS)
    wants_guide = any(w in q_low for w in ("攻略", "材料", "一图流", "配队", "教程"))

    seen_urls: set[str] = set()
    scored: list[tuple[float, int, ImageCandidate]] = []

    for idx, cand in enumerate(candidates):
        norm_url = cand.url.strip()
        if not norm_url or norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)

        score = 0.0
        haystack = f"{cand.title} {urllib.parse.unquote(cand.url)}".lower()
        host = (urllib.parse.urlsplit(norm_url).hostname or "").lower()
        matched_tokens = sum(1 for t in tokens if t in haystack)
        if tokens:
            score += 42.0 * (matched_tokens / len(tokens))
            if matched_tokens > 0:
                score += 10.0

        if cand.is_og_image:
            score += 18.0

        if cand.source_name in _WIKI_SOURCE_NAMES:
            if matched_tokens > 0 or not tokens:
                score += 26.0
        elif cand.source_name == "bilibili_article":
            score += 20.0 if matched_tokens > 0 else 8.0
        elif cand.source_name == "bilibili_video":
            score += 14.0 if matched_tokens > 0 else 4.0
        elif cand.source_name == "webpage":
            score += 16.0

        if any(host == d or host.endswith("." + d) for d in _LOW_QUALITY_GUIDE_DOMAINS):
            score -= 35.0
        if not wants_guide and any(w in haystack for w in _GUIDE_NOISE_TITLE_WORDS):
            score -= 28.0

        if cand.width > 0 and cand.height > 0:
            longest = max(cand.width, cand.height)
            shortest = min(cand.width, cand.height)
            if shortest >= 500 and longest >= 800:
                score += 12.0
            elif shortest >= 360 and longest >= 600:
                score += 6.0
            else:
                score -= 14.0
            if longest >= 1200:
                score += 5.0
            ratio = cand.width / max(1, cand.height)
            if wants_portrait and ratio >= 2.1:
                score -= 24.0
            elif max(ratio, 1.0 / max(ratio, 0.01)) > 3.5:
                score -= 18.0

        scored.append((score, -idx, cand))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [c for _, _, c in scored]


def verify_and_normalize_image_bytes(
    raw: bytes,
    *,
    min_short_side: int = MIN_HD_SHORT_SIDE,
    min_long_side: int = MIN_HD_LONG_SIDE,
) -> tuple[bytes, str, int, int, str]:
    """Verify raw bytes are a real HD image and normalize format/dimensions for QQ."""
    if not raw or len(raw) < 64:
        raise ValueError("Image payload is empty or too small")

    if PILImage is None:
        if raw.startswith(b"\xff\xd8\xff"):
            return raw, "jpg", 0, 0, "image/jpeg"
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return raw, "png", 0, 0, "image/png"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return raw, "gif", 0, 0, "image/gif"
        raise ValueError("Unsupported or invalid image data")

    with PILImage.open(io.BytesIO(raw)) as im:
        im.load()
        fmt = (im.format or "").upper()
        w, h = im.size
        short_side, long_side = min(w, h), max(w, h)
        if short_side < min_short_side or long_side < min_long_side:
            raise ValueError(
                f"Image resolution too low: {w}x{h} (min {min_short_side}x{min_long_side})"
            )

        is_animated = bool(getattr(im, "is_animated", False))
        if fmt == "GIF" and is_animated and len(raw) <= MAX_DIRECT_KEEP_BYTES:
            return raw, "gif", w, h, "image/gif"

        if (
            fmt in ("JPEG", "PNG")
            and max(w, h) <= MAX_DIRECT_KEEP_DIMENSION
            and len(raw) <= MAX_DIRECT_KEEP_BYTES
        ):
            ext = "jpg" if fmt == "JPEG" else "png"
            mime = "image/jpeg" if fmt == "JPEG" else "image/png"
            return raw, ext, w, h, mime

        work = im
        if max(w, h) > MAX_IMAGE_DIMENSION:
            work = im.copy()
            work.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), PILImage.Resampling.LANCZOS)
            w, h = work.size

        out_buf = io.BytesIO()
        has_alpha = work.mode in ("RGBA", "LA") or (
            work.mode == "P" and "transparency" in work.info
        )
        if has_alpha:
            if work.mode != "RGBA":
                work = work.convert("RGBA")
            work.save(out_buf, format="PNG", optimize=True)
            return out_buf.getvalue(), "png", w, h, "image/png"

        if work.mode != "RGB":
            work = work.convert("RGB")
        work.save(out_buf, format="JPEG", quality=92, optimize=True)
        return out_buf.getvalue(), "jpg", w, h, "image/jpeg"


def _query_targeted_wikis(
    query: str,
    *,
    http_get: Callable[..., tuple[int, str, str, bytes]],
) -> list[ImageCandidate]:
    low = query.lower()
    results: list[ImageCandidate] = []
    for inc_keys, exc_keys, src_name, api_url in _WIKI_RULES:
        if not any(k in low for k in inc_keys):
            continue
        if exc_keys and any(k in low for k in exc_keys):
            continue
        term = query
        for k in inc_keys:
            term = re.sub(re.escape(k), " ", term, flags=re.IGNORECASE)
        for g in _GENERIC_QUERY_WORDS:
            term = re.sub(re.escape(g), " ", term, flags=re.IGNORECASE)
        term = re.sub(r"\s+", " ", term).strip()
        if not term:
            continue

        search_terms = [term]
        parts = [p for p in re.split(r"[\s·•・/]+", term) if len(p) >= 2]
        if len(parts) >= 2:
            search_terms.append(parts[-1])

        origin = f"{urllib.parse.urlsplit(api_url).scheme}://{urllib.parse.urlsplit(api_url).netloc}/"
        for sterm in search_terms:
            params = urllib.parse.urlencode(
                {
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": sterm,
                    "gsrnamespace": 6,
                    "gsrlimit": 6,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "format": "json",
                }
            )
            try:
                _, _, _, body = http_get(
                    f"{api_url}?{params}",
                    headers={"Referer": origin},
                    timeout=6.0,
                    max_bytes=MAX_HTML_DOWNLOAD_BYTES,
                )
                hits = parse_mediawiki_image_results(body, source_name=src_name, wiki_origin=origin)
                if hits:
                    results.extend(hits)
                    break
            except Exception:
                continue
    return results


def _query_bilibili_search(
    query: str,
    *,
    search_type: str,
    http_get: Callable[..., tuple[int, str, str, bytes]],
) -> list[ImageCandidate]:
    params = urllib.parse.urlencode({"search_type": search_type, "keyword": query})
    url = f"https://api.bilibili.com/x/web-interface/search/type?{params}"
    _, _, _, body = http_get(
        url,
        headers={
            "Referer": "https://search.bilibili.com/",
            "Cookie": "buvid3=infoc;",
        },
        timeout=7.0,
        max_bytes=MAX_HTML_DOWNLOAD_BYTES,
    )
    return parse_bilibili_search_results(body, search_type=search_type)


def _query_360_images(
    query: str,
    *,
    http_get: Callable[..., tuple[int, str, str, bytes]],
    limit: int = 16,
) -> list[ImageCandidate]:
    params = urllib.parse.urlencode({"q": query, "src": "srp", "sn": 0, "pn": limit})
    url = f"https://image.so.com/j?{params}"
    _, _, _, body = http_get(
        url,
        headers={"Referer": "https://image.so.com/"},
        timeout=8.0,
        max_bytes=MAX_HTML_DOWNLOAD_BYTES,
    )
    return parse_360_image_results(body)


def _query_wikimedia_images(
    query: str,
    *,
    http_get: Callable[..., tuple[int, str, str, bytes]],
    limit: int = 6,
) -> list[ImageCandidate]:
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "search",
            "gsrsearch": query,
            "gsrnamespace": 6,
            "gsrlimit": limit,
            "prop": "imageinfo",
            "iiprop": "url|size|mime",
            "format": "json",
        }
    )
    url = f"https://commons.wikimedia.org/w/api.php?{params}"
    _, _, _, body = http_get(
        url,
        headers={"User-Agent": WIKIMEDIA_USER_AGENT},
        timeout=7.0,
        max_bytes=MAX_HTML_DOWNLOAD_BYTES,
    )
    return parse_mediawiki_image_results(
        body, source_name="wikimedia", wiki_origin="https://commons.wikimedia.org/"
    )


def search_and_download_images(
    query: str,
    *,
    count: int = 3,
    source_url: str = "",
    output_dir: str | Path,
    max_count: int = 4,
    total_timeout_sec: float = 20.0,
    http_get: Callable[..., tuple[int, str, str, bytes]] | None = None,
) -> list[FetchedImage]:
    """Search HD web images across Wiki/Bilibili/360/source_url, verify, and save locally."""
    q = str(query or "").strip()
    src_u = str(source_url or "").strip()
    if not q and not src_u:
        return []

    target_count = max(1, min(int(count or 3), max(1, int(max_count or 4))))
    getter = http_get or _http_get_bytes
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(5.0, float(total_timeout_sec))

    fetched: list[FetchedImage] = []
    seen_hashes: set[str] = set()
    source_counts: dict[str, int] = {}
    ts_tag = time.strftime("%Y%m%d%H%M%S")

    def _save_verified(
        raw_bytes: bytes,
        *,
        title: str,
        orig_url: str,
        source_name: str,
        min_short: int,
        min_long: int,
    ) -> bool:
        norm_bytes, ext, w, h, mime = verify_and_normalize_image_bytes(
            raw_bytes, min_short_side=min_short, min_long_side=min_long
        )
        digest = hashlib.sha256(norm_bytes).hexdigest()
        if digest in seen_hashes:
            return False
        seen_hashes.add(digest)
        fname = f"hakimi_webimg_{ts_tag}_{digest[:8]}.{ext}"
        save_path = out_dir / fname
        save_path.write_bytes(norm_bytes)
        try:
            os.chmod(save_path, 0o644)
        except OSError:
            pass
        host = (urllib.parse.urlsplit(orig_url).hostname or "").lower()
        fetched.append(
            FetchedImage(
                path=str(save_path),
                title=title or q or host,
                source_host=host,
                source_name=source_name,
                width=w,
                height=h,
                ext=ext,
                original_url=orig_url,
                mime_type=mime,
            )
        )
        source_counts[source_name] = source_counts.get(source_name, 0) + 1
        return True

    def _try_download_candidates(
        cands: list[ImageCandidate],
        *,
        min_short: int = MIN_HD_SHORT_SIDE,
        min_long: int = MIN_HD_LONG_SIDE,
        enforce_diversity: bool = True,
    ) -> None:
        max_attempts = max(target_count * 5, 12)
        attempts = 0
        deferred: list[ImageCandidate] = []
        for cand in cands:
            if len(fetched) >= target_count or time.monotonic() >= deadline:
                break
            if (
                enforce_diversity
                and target_count >= 3
                and source_counts.get(cand.source_name, 0) >= 2
            ):
                deferred.append(cand)
                continue
            if cand.width > 0 and cand.height > 0:
                if min(cand.width, cand.height) < min_short or max(cand.width, cand.height) < min_long:
                    continue
            if attempts >= max_attempts:
                break
            attempts += 1

            urls_to_try = [cand.url]
            if cand.fallback_url and cand.fallback_url != cand.url:
                urls_to_try.append(cand.fallback_url)

            for attempt_url in urls_to_try:
                if time.monotonic() >= deadline:
                    break
                remaining = max(2.0, min(7.0, deadline - time.monotonic()))
                referer = infer_referer(attempt_url, cand.source_url)
                try:
                    _, final_url, ct, raw = getter(
                        attempt_url,
                        headers={
                            "Referer": referer,
                            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                        },
                        timeout=remaining,
                        max_bytes=MAX_IMAGE_DOWNLOAD_BYTES,
                    )
                    if ct and "text/html" in ct.lower():
                        continue
                    if _save_verified(
                        raw,
                        title=cand.title,
                        orig_url=final_url or attempt_url,
                        source_name=cand.source_name,
                        min_short=min_short,
                        min_long=min_long,
                    ):
                        break
                except Exception:
                    continue

        if deferred and len(fetched) < target_count and time.monotonic() < deadline:
            _try_download_candidates(
                deferred,
                min_short=min_short,
                min_long=min_long,
                enforce_diversity=False,
            )

    # Stage 1: Direct image URL or webpage extraction if source_url is provided
    if src_u and time.monotonic() < deadline:
        try:
            remaining = max(2.0, min(9.0, deadline - time.monotonic()))
            _, final_url, ct, body = getter(
                src_u,
                headers={"Referer": infer_referer(src_u)},
                timeout=remaining,
                max_bytes=MAX_IMAGE_DOWNLOAD_BYTES,
            )
            ct_low = (ct or "").lower()
            is_direct_img = ct_low.startswith("image/") or (
                any((urllib.parse.urlsplit(final_url).path or "").lower().endswith(e) for e in _IMAGE_EXTENSIONS)
                and "text/html" not in ct_low
            )
            if is_direct_img:
                _save_verified(
                    body,
                    title=q,
                    orig_url=final_url or src_u,
                    source_name="direct_url",
                    min_short=MIN_DIRECT_IMAGE_DIM,
                    min_long=MIN_DIRECT_IMAGE_DIM,
                )
            elif "html" in ct_low or b"<html" in body[:512].lower() or b"<img" in body[:4096].lower():
                page_cands = extract_images_from_html(body[:MAX_HTML_DOWNLOAD_BYTES], final_url or src_u)
                ranked_page = rank_candidates(page_cands, q)
                _try_download_candidates(ranked_page)
        except Exception:
            pass

    if len(fetched) >= target_count or not q or time.monotonic() >= deadline:
        return fetched

    # Stage 2: Query Wikis + Bilibili (article & video) + 360 in parallel for speed & freshness
    search_cands: list[ImageCandidate] = []
    tasks: list[Callable[[], list[ImageCandidate]]] = [
        lambda: _query_targeted_wikis(q, http_get=getter),
        lambda: _query_bilibili_search(q, search_type="article", http_get=getter),
        lambda: _query_bilibili_search(q, search_type="video", http_get=getter),
        lambda: _query_360_images(q, http_get=getter),
    ]
    pool = ThreadPoolExecutor(max_workers=len(tasks))
    try:
        futs = [pool.submit(fn) for fn in tasks]
        done, _ = wait_futures(futs, timeout=max(2.0, min(8.0, deadline - time.monotonic())))
        for fut in done:
            try:
                search_cands.extend(fut.result())
            except Exception:
                continue
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    ranked = rank_candidates(search_cands, q)
    if ranked:
        _try_download_candidates(
            ranked, min_short=MIN_HD_SHORT_SIDE, min_long=MIN_HD_LONG_SIDE
        )
        if not fetched and time.monotonic() < deadline:
            _try_download_candidates(
                ranked, min_short=MIN_FALLBACK_DIM, min_long=MIN_FALLBACK_DIM
            )

    # Stage 3: Wikimedia Commons fallback if still short
    if len(fetched) < target_count and time.monotonic() < deadline:
        try:
            wm_cands = _query_wikimedia_images(q, http_get=getter)
            if wm_cands:
                _try_download_candidates(rank_candidates(wm_cands, q))
        except Exception:
            pass

    return fetched
