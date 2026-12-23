from __future__ import annotations

import re
from typing import Any, Callable, Iterable

try:
    from .config import GuardConfig
except ImportError:
    from config import GuardConfig

HELP_MENU = "\n\n安全模式\n/safe_mode 管理风控白名单与安全模式，仅管理员"

SAFE_MODE_USAGE = (
    "用法（仅管理员，修改即时生效并持久化）：\n"
    "/safe_mode [status|list] — 查看当前安全模式与白名单\n"
    "/safe_mode add <QQ号/@某人...> — 添加免风控白名单\n"
    "/safe_mode del <QQ号/@某人...> — 移除免风控白名单\n"
    "/safe_mode clear — 清空额外白名单（不影响管理员自动豁免）\n"
    "/safe_mode admin on|off — 开关管理员自动免风控\n"
    "/safe_mode allow_sexual on|off — 开关普通群员移除 Safe Mode 的 sexual 限制"
)

_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_TRUE_TOKENS = frozenset({"on", "true", "1", "yes", "enable", "enabled", "开", "开启"})
_FALSE_TOKENS = frozenset({"off", "false", "0", "no", "disable", "disabled", "关", "关闭"})


def extract_mentioned_ids(event: Any) -> list[str]:
    """Extract mentioned user IDs from At message components, excluding bot self and @all."""
    if event is None or not hasattr(event, "get_messages"):
        return []
    self_id = ""
    get_self = getattr(event, "get_self_id", None)
    if callable(get_self):
        try:
            raw_self = get_self()
            if raw_self is not None:
                self_id = str(raw_self).strip()
        except Exception:
            self_id = ""

    result: list[str] = []
    seen: set[str] = set()
    try:
        messages = event.get_messages() or []
    except Exception:
        return []
    for comp in messages:
        comp_type = type(comp).__name__
        qq_val = getattr(comp, "qq", None)
        if qq_val is None and comp_type != "At":
            continue
        if qq_val is None:
            continue
        uid = str(qq_val).strip()
        if not uid or uid.lower() == "all" or (self_id and uid == self_id):
            continue
        if uid not in seen:
            seen.add(uid)
            result.append(uid)
    return result


def _parse_bool_token(token: str) -> bool | None:
    low = token.strip().lower()
    if low in _TRUE_TOKENS:
        return True
    if low in _FALSE_TOKENS:
        return False
    return None


def _collect_target_ids(
    tokens: list[str], mentioned_ids: Iterable[str]
) -> tuple[list[str], list[str]]:
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()

    for uid in mentioned_ids:
        cleaned = str(uid).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            valid.append(cleaned)

    for raw in tokens:
        for piece in raw.replace("，", ",").split(","):
            s = piece.strip().lstrip("@")
            if not s:
                continue
            if _USER_ID_RE.fullmatch(s):
                if s not in seen:
                    seen.add(s)
                    valid.append(s)
            else:
                invalid.append(s)
    return valid, invalid


def render_safe_mode_status(cfg: GuardConfig, admin_ids: Iterable[str]) -> str:
    admins = [str(x).strip() for x in admin_ids if str(x).strip()]
    wl = list(cfg.safety_bypass_whitelist)
    wl_text = "、".join(wl) if wl else "（空）"
    lines = [
        "【安全模式状态】",
        f"- 管理员自动免风控：{'开启' if cfg.admin_safety_bypass else '关闭'}（admins_id: {len(admins)} 人）",
        f"- 普通群员移除 sexual 限制：{'开启' if cfg.safe_mode_remove_sexual else '关闭'}",
        f"- 白名单生效层：SafeMode={cfg.admin_bypass_safe_mode_prompt} / 内容审核={cfg.admin_bypass_content_safety} / Gemini放宽={cfg.admin_bypass_gemini_safety}",
        f"- xAI 原生搜索：web_search={cfg.xai_native_web_search} / x_search={cfg.xai_native_x_search}",
        f"- 额外免风控白名单（{len(wl)} 人）：{wl_text}",
        "发送 /safe_mode help 查看管理用法。",
    ]
    return "\n".join(lines)


def handle_safe_mode_command(
    raw_args: str,
    *,
    cfg: GuardConfig,
    admin_ids: Iterable[str],
    mentioned_ids: Iterable[str] = (),
    apply_and_save: Callable[[dict[str, Any]], GuardConfig],
) -> str:
    """Handle `/safe_mode` admin command and persist updates via apply_and_save."""
    tokens = [t for t in str(raw_args or "").strip().split() if t]
    if not tokens:
        return render_safe_mode_status(cfg, admin_ids)

    action = tokens[0].strip().lower()
    rest = tokens[1:]

    if action in ("help", "h", "?", "帮助"):
        return SAFE_MODE_USAGE

    if action in ("status", "list", "ls", "show", "状态", "列表"):
        return render_safe_mode_status(cfg, admin_ids)

    if action in ("add", "添加", "加"):
        targets, invalid = _collect_target_ids(rest, mentioned_ids)
        if not targets:
            if invalid:
                return f"无效的用户 ID：{', '.join(invalid)}\n{SAFE_MODE_USAGE}"
            return "请提供要加入白名单的 QQ 号或在群里 @ 对方。\n示例：/safe_mode add 12345678"

        current = list(cfg.safety_bypass_whitelist)
        added: list[str] = []
        existed: list[str] = []
        for uid in targets:
            if uid in current:
                existed.append(uid)
            else:
                current.append(uid)
                added.append(uid)

        if added:
            try:
                apply_and_save({"safety_bypass_whitelist": current})
            except Exception as exc:
                return f"保存白名单失败，配置未变更：{exc}"

        parts: list[str] = []
        if added:
            parts.append(f"已加入免风控白名单：{'、'.join(added)}")
        if existed:
            parts.append(f"已在白名单中：{'、'.join(existed)}")
        if invalid:
            parts.append(f"已忽略无效 ID：{'、'.join(invalid)}")
        parts.append(f"当前额外白名单共 {len(current)} 人。")
        return "\n".join(parts)

    if action in ("del", "rm", "remove", "delete", "删除", "删", "移除"):
        targets, invalid = _collect_target_ids(rest, mentioned_ids)
        if not targets:
            if invalid:
                return f"无效的用户 ID：{', '.join(invalid)}\n{SAFE_MODE_USAGE}"
            return "请提供要移除的 QQ 号或在群里 @ 对方。\n示例：/safe_mode del 12345678"

        admin_set = {str(x).strip() for x in admin_ids if str(x).strip()}
        current = list(cfg.safety_bypass_whitelist)
        removed: list[str] = []
        missing: list[str] = []
        admin_notes: list[str] = []

        for uid in targets:
            if uid in current:
                current.remove(uid)
                removed.append(uid)
            else:
                missing.append(uid)
                if uid in admin_set and cfg.admin_safety_bypass:
                    admin_notes.append(uid)

        if removed:
            try:
                apply_and_save({"safety_bypass_whitelist": current})
            except Exception as exc:
                return f"保存白名单失败，配置未变更：{exc}"

        parts = []
        if removed:
            parts.append(f"已从免风控白名单移除：{'、'.join(removed)}")
        if missing:
            parts.append(f"不在额外白名单中：{'、'.join(missing)}")
        if admin_notes:
            parts.append(
                f"提示：{'、'.join(admin_notes)} 属于管理员（admins_id），由 admin_safety_bypass 自动免风控。"
            )
        if invalid:
            parts.append(f"已忽略无效 ID：{'、'.join(invalid)}")
        parts.append(f"当前额外白名单共 {len(current)} 人。")
        return "\n".join(parts)

    if action in ("clear", "清空"):
        if not cfg.safety_bypass_whitelist:
            return "额外免风控白名单本来就是空的（不影响管理员自动免风控）。"
        count = len(cfg.safety_bypass_whitelist)
        try:
            apply_and_save({"safety_bypass_whitelist": []})
        except Exception as exc:
            return f"清空白名单失败，配置未变更：{exc}"
        return f"已清空额外免风控白名单（移除 {count} 人）；管理员自动免风控不受影响。"

    if action in ("admin", "管理员"):
        if not rest:
            return f"管理员自动免风控当前为：{'开启' if cfg.admin_safety_bypass else '关闭'}\n用法：/safe_mode admin on|off"
        val = _parse_bool_token(rest[0])
        if val is None:
            return "参数无效，请使用 on 或 off。示例：/safe_mode admin on"
        try:
            apply_and_save({"admin_safety_bypass": val})
        except Exception as exc:
            return f"保存失败，配置未变更：{exc}"
        return f"已{'开启' if val else '关闭'}管理员自动免风控（即时生效）。"

    if action in ("allow_sexual", "sexual", "allow-sexual"):
        if not rest:
            return (
                f"普通群员移除 Safe Mode 的 sexual 限制当前为："
                f"{'开启（已移除 sexual 限制）' if cfg.safe_mode_remove_sexual else '关闭（保留 sexual 限制）'}\n"
                "用法：/safe_mode allow_sexual on|off"
            )
        val = _parse_bool_token(rest[0])
        if val is None:
            return "参数无效，请使用 on 或 off。示例：/safe_mode allow_sexual on"
        try:
            apply_and_save({"safe_mode_remove_sexual": val})
        except Exception as exc:
            return f"保存失败，配置未变更：{exc}"
        return (
            "已为普通群员移除 Safe Mode 的 sexual 限制（即时生效）。"
            if val
            else "已恢复普通群员 Safe Mode 的 sexual 限制（即时生效）。"
        )

    return f"未知子命令：{tokens[0]}\n{SAFE_MODE_USAGE}"
