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

import json
import os
import pathlib
import re
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
STACK = pathlib.Path(os.environ.get("STACK_DIR", "/home/ubuntu/astrbot-stack"))
SMTP_PATH = pathlib.Path("/etc/hajimi-napcat-guardian/smtp.json")

ALLOWED_EMAIL_DOMAINS = ("example.com", "example.local", "example.org", "users.noreply.github.com")

SECRET_PATTERNS = [
    ("private_key", re.compile(r"BEGIN (?:OPENSSH|RSA|EC|DSA|PGP) PRIVATE KEY")),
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


def harvest_live_needles() -> dict[str, str]:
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


def target_files(staged_only: bool) -> list[pathlib.Path]:
    if staged_only:
        cmd = ["git", "-C", str(REPO), "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"]
    else:
        cmd = ["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    raw = subprocess.check_output(cmd)
    out = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        p = REPO / item.decode("utf-8")
        if p.is_file():
            out.append(p)
    return out


def main() -> int:
    staged_only = "--staged" in sys.argv
    files = target_files(staged_only)
    needles = harvest_live_needles()
    findings: list[str] = []

    for fp in files:
        rel = fp.relative_to(REPO).as_posix()
        data = fp.read_bytes()
        if b"\x00" in data[:8192]:
            for val, label in needles.items():
                if len(val) >= 8 and val.encode("utf-8") in data:
                    findings.append(f"[LIVE_MATCH:{label}] {rel} (binary)")
            continue

        txt = data.decode("utf-8", errors="replace")
        for idx, line in enumerate(txt.splitlines(), 1):
            for name, pat in SECRET_PATTERNS:
                if pat.search(line):
                    findings.append(f"[SECRET:{name}] {rel}:{idx}")
            for m in EMAIL_RE.finditer(line):
                domain = m.group(1).lower()
                if not any(domain == d or domain.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS):
                    findings.append(f"[EMAIL] {rel}:{idx}: domain={domain}")
            if not UA_HINT_RE.search(line):
                for m in IPV4_RE.finditer(line):
                    ip = m.group(1)
                    if ip not in {"127.0.0.1", "0.0.0.0"} and not ip.startswith(("0.", "127.")):
                        findings.append(f"[IPV4] {rel}:{idx}: {ip}")
            for val, label in needles.items():
                if val in line:
                    findings.append(f"[LIVE_MATCH:{label}] {rel}:{idx}")

    if findings:
        print(f"LEAK CHECK FAILED ({len(findings)} finding(s)):", file=sys.stderr)
        for item in findings[:40]:
            print("  -", item, file=sys.stderr)
        return 1

    print(f"LEAK CHECK PASS ({len(files)} files scanned, {len(needles)} live needles cross-checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
