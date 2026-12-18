#!/usr/bin/env python3
"""Pre-commit / post-sync leak scanner for super-hajimi-bot.

Checks tracked/staged files for:
1. Generic secret patterns (private keys, API keys, live cookies, tokens).
2. Non-placeholder email addresses and non-loopback/non-UA IPv4 addresses.
3. Optional live-host cross-check: if ~/astrbot-stack exists locally, harvests
   real runtime credentials/IDs/emails in memory (never prints them) and fails
   if any of them appear in the repository.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import unicodedata

REPO = pathlib.Path(os.environ.get("HAJIMI_SCAN_REPO") or pathlib.Path(__file__).resolve().parent.parent)
STACK = pathlib.Path(os.environ.get("STACK_DIR", "/home/ubuntu/astrbot-stack"))
SMTP_PATH = pathlib.Path("/etc/hajimi-napcat-guardian/smtp.json")

ALLOWED_EMAIL_DOMAINS = ("example.com", "example.local", "example.org", "users.noreply.github.com")

SECRET_PATTERNS = [
    ("private_key", re.compile(r"BEGIN (?:OPENSSH|RSA|EC|DSA|PGP) PRIVATE KEY")),
    ("other_key", re.compile(r"(?:xai-|AQ\.)[A-Za-z0-9_.-]{20,}")),
    ("bearer_token", re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("credential_url", re.compile(r"https?://[^/\s:@]+:[^/\s@]{5,}@")),
    ("generic_private_key", re.compile(r"-----BEGIN (?:ENCRYPTED )?PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"AIza[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")),
    ("openai_like_key", re.compile(r"sk-(?:proj-)?[A-Za-z0-9_-]{28,}")),
    ("bili_cookie_val", re.compile(r"(?:SESSDATA|bili_jct)=[A-Za-z0-9%_.-]{16,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{16,}")),
]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
IPV4_RE = re.compile(r"(?<!\d)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)")
UA_HINT_RE = re.compile(r"Chrome/|Edg/|Firefox/|Safari/|Mozilla/", re.IGNORECASE)

NON_SECRET_VALUES = {
    "true", "false", "default", "asia/shanghai", "0.0.0.0", "127.0.0.1", "localhost",
    "qq-napcat", "aiocqhttp", "ubuntu-desktop", "astrbot", "napcat", "array", "version",
    "bilibili", "youtube", "pixiv", "douyin", "weibo", "kuaishou", "tiktok", "twitter",
    "xhs", "zhihu", "nga", "acfun", "xiaoheihe", "instagram", "netease",
    "all_unanswered_errors", "block_only", "video_only", "intro_only",
    "gemini_tts", "gemini-4-hydrogen", "gemini-4-neon", "gemini-flash-latest",
    "gemini-2.5-flash-preview-tts", "gemini-nano-banana-3", "grok-4.7",
    "hakimi_gemini_tts", "hakimi_gemini_image/gemini-nano-banana-3",
    "https://pypi.org/simple", "ws://astrbot:6199/ws",
}


def _load_json(path: pathlib.Path):
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def harvest_live_needles(strict=False) -> dict[str, str]:
    """Read live host configs if readable (non-fatal if absent or permission-denied)."""
    needles: dict[str, str] = {}

    def add(label: str, val: object, min_len: int = 7) -> None:
        if val is None:
            return
        s = str(val).strip()
        if len(s) < min_len or s.lower() in NON_SECRET_VALUES:
            return
        if s.isdigit() and len(s) < 7:
            return
        needles.setdefault(s, label)

    def walk(obj, prefix: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in {"__template_key", "model", "provider_type", "type", "timezone", "version", "max_context_tokens", "fallback_max_tokens"}:
                    continue
                if isinstance(v, (str, int)):
                    if any(w in kl for w in ("key", "token", "secret", "pass", "cookie", "auth", "qq", "admin", "email", "mail", "account", "umo", "whitelist", "blacklist", "ignored_sender", "username")):
                        add(f"{prefix}.{k}", v, min_len=7)
                else:
                    walk(v, f"{prefix}.{k}")
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, (str, int)):
                    if any(w in prefix.lower() for w in ("admin", "white", "black", "ignored", "key", "token", "group", "uid", "monitor")):
                        add(prefix, item, min_len=7)
                else:
                    walk(item, prefix)

    if STACK.is_dir():
        for rel in ("credentials.json", "data/cmd_config.json", "data/plugin_data/bili_live_notice/monitor_config.json"):
            d = _load_json(STACK / rel)
            if strict and d is None and rel in ("credentials.json", "data/cmd_config.json"):
                raise RuntimeError("Required private comparison data unavailable")
            if d is not None:
                walk(d, rel)
        cfg_dir = STACK / "data/config"
        if cfg_dir.is_dir():
            for f in sorted(cfg_dir.glob("*.json")):
                d = _load_json(f)
                if d is not None:
                    walk(d, f.name)
        for p in (STACK / "compose.override.yaml", STACK / "napcat/machine-id", STACK / "napcat/napcat-auth.env", STACK / ".env"):
            try:
                is_f = p.is_file()
            except OSError:
                continue
            if is_f:
                try:
                    txt = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for m in re.finditer(r"(?<!\d)(\d{7,12})(?!\d)", txt):
                    if not (m.group(1).startswith("17") and len(m.group(1)) == 10):
                        add(p.name, m.group(1), min_len=7)
                for m in re.finditer(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})", txt, re.IGNORECASE):
                    add(f"{p.name}:mac", m.group(1), min_len=17)

    smtp_d = _load_json(SMTP_PATH)
    if strict and (not STACK.is_dir() or smtp_d is None or not needles):
        raise RuntimeError("Missing required host privacy checks")
    if smtp_d is not None:
        walk(smtp_d, "smtp.json")

    # Optional untracked local denylist inside .git/leak-denylist.txt
    denylist = REPO / ".git/leak-denylist.txt"
    if denylist.is_file():
        for line in denylist.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                add("local_denylist", s, min_len=6)

    return needles


def git(*args):
    return subprocess.check_output(["git", "-C", str(REPO), *args])


def targets(tree=None, staged=False):
    if staged or tree:
        if not staged and not re.fullmatch(r"[0-9a-f]{40,64}", tree):
            raise ValueError("Invalid tree")
        listing = git("ls-files", "--stage", "-z") if staged else git("ls-tree", "-rz", tree)
        for row in listing.split(b"\0"):
            if not row:
                continue
            meta, path = row.split(b"\t", 1)
            if staged:
                mode, oid, stage = meta.split()
                kind = b"blob" if stage == b"0" else b"unmerged"
            else:
                mode, kind, oid = meta.split()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                raise ValueError("Non-regular file")
            yield path.decode(), git("cat-file", "blob", oid.decode())
    else:
        for item in git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0"):
            if not item:
                continue
            fp = REPO / item.decode()
            if fp.is_symlink() or not fp.resolve().is_relative_to(REPO.resolve()):
                raise ValueError("Unsafe source path")
            if fp.is_file():
                yield item.decode(), fp.read_bytes()


def message_safe(message, needles):
    """Stricter than source scanning. Public prose has no need for even test IDs."""
    if not message.strip() or len(message) > 4096:
        return False
    if any(c != "\n" and (unicodedata.category(c).startswith("C") or c in "\u2028\u2029")
           for c in message):
        return False
    normalized = unicodedata.normalize("NFKC", message)
    for text in (message, normalized):
        if (any(value in text for value in needles)
                or any(pattern.search(text) for _, pattern in SECRET_PATTERNS)
                or EMAIL_RE.search(text) or IPV4_RE.search(text)):
            return False
        # A Git tree ID is generated locally and may contain long runs of digits.
        prose = re.sub(r"\nReviewed-tree: (?:[0-9a-f]{40}|[0-9a-f]{64})\n?\Z", "", text)
        prose = re.sub(r"\nAutomated daily live sync \(\d{4}-\d{2}-\d{2}\)\.\n", "\n", prose)
        if re.search(r"(?i)(?:https?://|ssh://|/Users/|/home/|@[a-z0-9_]|"
                     r"(?:api[ _-]?key|token|password|secret|cookie|授权码|密码|密钥)\s*[=:]\s*\S|"
                     r"(?<!\d)\d(?:[ -]?\d){6,}|(?:[a-f0-9]{1,4}:){3,}|[a-f0-9]{32,})", prose):
            return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--tree")
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--commit-message", action="store_true")
    ap.add_argument("--require-live", action="store_true")
    opts = ap.parse_args()
    needles = harvest_live_needles(strict=opts.require_live)
    if opts.commit_message:
        # Do not echo the message, even in error diagnostics.
        message = sys.stdin.buffer.read(16385)
        return 0 if message_safe(message.decode("utf-8"), needles) else 1
    findings: list[str] = []
    count = 0
    for rel, data in targets(opts.tree, opts.staged):
        count += 1
        if (any(secret in rel for secret in needles) or EMAIL_RE.search(rel)
                or any(p.search(rel) for _, p in SECRET_PATTERNS)
                or any(c in rel for c in "\r\n\t")
                or re.search(r"(?i)(^|/)(?:\.env(?!\.example$).*|credentials\.json|cmd_config\.json|"
                             r"smtp\.json|memories\.json|cookies?\.(?:txt|json)|id_rsa|id_ed25519|"
                             r"[^/]+\.(?:db|sqlite3?|pem|key|log|jsonl|bak|p12|tar|zip|gz))$", rel)):
            findings.append("[PRIVATE_PATH] name suppressed")
            continue
        if b"\x00" in data:
            # Existing assets may contain fonts and icons. New binary diffs are
            # separately refused by the immutable snapshot check before AI.
            if any(val.encode() in data for val in needles):
                findings.append("[LIVE_MATCH] binary")
            continue

        txt = data.decode("utf-8")
        for idx, line in enumerate(txt.splitlines(), 1):
            for name, pat in SECRET_PATTERNS:
                if pat.search(line):
                    findings.append(f"[SECRET:{name}] {rel}:{idx}")
            for m in EMAIL_RE.finditer(line):
                domain = m.group(1).lower()
                if not any(domain == d or domain.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS):
                    findings.append(f"[EMAIL] {rel}:{idx}")
            if not UA_HINT_RE.search(line):
                for m in IPV4_RE.finditer(line):
                    ip = m.group(1)
                    if ip not in {"127.0.0.1", "0.0.0.0"} and not ip.startswith(("0.", "127.")):
                        findings.append(f"[IPV4] {rel}:{idx}")
            for val, label in needles.items():
                if val in line:
                    findings.append(f"[LIVE_MATCH] {rel}:{idx}")

    if findings:
        print(f"LEAK CHECK FAILED ({len(findings)} finding(s)):", file=sys.stderr)
        for item in findings[:40]:
            print("  -", item, file=sys.stderr)
        return 1

    print(f"LEAK CHECK PASS ({count} files scanned, {len(needles)} live needles cross-checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
