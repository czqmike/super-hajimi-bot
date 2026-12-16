from __future__ import annotations

from copy import deepcopy
import gc
from typing import Any, Mapping

from astrbot.api import logger

from .store import MemoryConfig, normalize_group_target

GROUP_MEMORY_PROFILE_NAME = "群聊记忆增强"


def whitelist_entry_to_umop(entry: str) -> str:
    """Convert a whitelist group ID or UMO to an AstrBot UMOP route pattern."""
    norm = normalize_group_target(entry)
    if not norm:
        return ""
    if ":GroupMessage:" in norm:
        return norm
    return f":GroupMessage:{norm}"


DEFAULT_GROUP_MAX_STEPS = 16


def build_group_memory_profile_config(
    default_conf: Mapping[str, Any],
    *,
    icl_max_messages: int = 60,
    history_max_messages: int = 700,
    group_max_steps: int = DEFAULT_GROUP_MAX_STEPS,
) -> dict[str, Any]:
    """Build a synced profile dict inheriting default settings with native group LTM enabled."""
    merged = deepcopy(dict(default_conf))
    ltm = deepcopy(merged.get("provider_ltm_settings") or {})
    if not isinstance(ltm, dict):
        ltm = {}
    ltm["group_icl_enable"] = True
    ltm["group_message_max_cnt"] = max(5, int(icl_max_messages))
    ltm["group_message_history_enable"] = True
    ltm["group_message_history_max_cnt"] = max(50, int(history_max_messages))
    merged["provider_ltm_settings"] = ltm
    if group_max_steps > 0:
        agent = merged.get("agent")
        if isinstance(agent, dict):
            agent_cfg = agent.get("config")
            if isinstance(agent_cfg, dict):
                misc = agent_cfg.get("misc")
                if isinstance(misc, dict):
                    try:
                        cur_steps = int(misc.get("max_steps", group_max_steps))
                    except (TypeError, ValueError):
                        cur_steps = group_max_steps
                    misc["max_steps"] = min(cur_steps, int(group_max_steps)) if cur_steps > 0 else int(group_max_steps)
    return merged


def _find_managed_profile_id(acm: Any) -> str | None:
    try:
        conf_list = acm.get_conf_list()
    except Exception:
        return None
    for info in conf_list:
        if not isinstance(info, Mapping):
            continue
        cid = str(info.get("id") or "")
        name = str(info.get("name") or "")
        if cid and cid != "default" and name == GROUP_MEMORY_PROFILE_NAME:
            return cid
    return None


def _is_matching_core_lifecycle(candidate: Any, context: Any, acm: Any) -> bool:
    if candidate is None or isinstance(candidate, (type, dict, list, tuple, set)):
        return False
    reload_fn = getattr(candidate, "reload_pipeline_scheduler", None)
    if not callable(reload_fn):
        return False
    if getattr(candidate, "astrbot_config_mgr", None) is acm:
        return True
    if getattr(candidate, "star_context", None) is context:
        return True
    return False


def _resolve_core_lifecycle(context: Any, acm: Any) -> Any | None:
    for attr in ("core_lifecycle", "_core_lifecycle"):
        candidate = getattr(context, attr, None)
        if candidate is not None and callable(
            getattr(candidate, "reload_pipeline_scheduler", None)
        ):
            return candidate

    seen_dicts: set[int] = set()
    for target in (acm, context):
        if target is None:
            continue
        for ref in gc.get_referrers(target):
            if _is_matching_core_lifecycle(ref, context, acm):
                return ref
            if isinstance(ref, dict):
                ref_id = id(ref)
                if ref_id in seen_dicts:
                    continue
                seen_dicts.add(ref_id)
                for owner in gc.get_referrers(ref):
                    if _is_matching_core_lifecycle(owner, context, acm):
                        return owner
    return None


async def _ensure_pipeline_scheduler(
    context: Any,
    acm: Any,
    profile_id: str,
    *,
    created_new: bool,
) -> tuple[bool, bool]:
    """Register or refresh PipelineScheduler for profile_id before routing traffic to it.

    Returns (scheduler_ready, reloaded).
    """
    core_lifecycle = _resolve_core_lifecycle(context, acm)
    if core_lifecycle is None:
        if created_new and type(acm).__name__ == "AstrBotConfigManager":
            logger.warning(
                "LongTermMemory native group sync: core_lifecycle unavailable for new profile=%s; "
                "skipping route activation until AstrBot restart initializes PipelineScheduler",
                profile_id,
            )
            return False, False
        return True, False

    mapping = getattr(core_lifecycle, "pipeline_scheduler_mapping", None)
    try:
        await core_lifecycle.reload_pipeline_scheduler(profile_id)
    except Exception as exc:
        logger.warning(
            "LongTermMemory native group sync: failed reloading PipelineScheduler for profile=%s (%s: %s)",
            profile_id,
            type(exc).__name__,
            exc,
        )
        if isinstance(mapping, Mapping):
            return profile_id in mapping, False
        return not created_new, False

    if isinstance(mapping, Mapping):
        if profile_id not in mapping:
            logger.warning(
                "LongTermMemory native group sync: reload_pipeline_scheduler did not register profile=%s",
                profile_id,
            )
            return False, False
    return True, True


async def sync_native_group_memory(
    context: Any,
    cfg: MemoryConfig,
) -> dict[str, Any]:
    """Synchronize AstrBot native per-group context/history routing with group_memory_whitelist."""
    acm = getattr(context, "astrbot_config_mgr", None)
    ucr = getattr(acm, "ucr", None) if acm is not None else None
    if acm is None or ucr is None:
        return {"synced": False, "reason": "no_acm", "profile_id": None, "routes": []}

    desired_umops: list[str] = []
    if cfg.enabled and cfg.group_memory_enabled:
        for entry in cfg.group_memory_whitelist:
            umop = whitelist_entry_to_umop(entry)
            if umop and umop not in desired_umops:
                desired_umops.append(umop)

    profile_id = _find_managed_profile_id(acm)
    existing_routing = dict(getattr(ucr, "umop_to_conf_id", {}) or {})

    if not desired_umops:
        if profile_id:
            new_routing = {
                pattern: cid
                for pattern, cid in existing_routing.items()
                if cid != profile_id
            }
            if new_routing != existing_routing:
                await ucr.update_routing_data(new_routing)
                logger.info(
                    "LongTermMemory native group sync: cleared routes for profile=%s",
                    profile_id,
                )
        return {
            "synced": True,
            "profile_id": profile_id,
            "routes": [],
        }

    synced_cfg = build_group_memory_profile_config(
        acm.default_conf,
        icl_max_messages=cfg.group_icl_max_messages,
        history_max_messages=cfg.group_history_max_messages,
    )

    created_new = False
    if profile_id and profile_id in getattr(acm, "confs", {}):
        conf_obj = acm.confs[profile_id]
        save_async = getattr(conf_obj, "save_config_async", None)
        if callable(save_async):
            await save_async(replace_config=synced_cfg)
        else:
            conf_obj.save_config(replace_config=synced_cfg)
    else:
        profile_id = await acm.create_conf(
            config=synced_cfg,
            name=GROUP_MEMORY_PROFILE_NAME,
        )
        created_new = True
        logger.info(
            "LongTermMemory native group sync: created profile=%s (%s)",
            profile_id,
            GROUP_MEMORY_PROFILE_NAME,
        )

    scheduler_ready, scheduler_reloaded = await _ensure_pipeline_scheduler(
        context,
        acm,
        profile_id,
        created_new=created_new,
    )
    if not scheduler_ready:
        logger.warning(
            "LongTermMemory native group sync: skipped route update for profile=%s because PipelineScheduler is not ready",
            profile_id,
        )
        return {
            "synced": False,
            "reason": "scheduler_not_registered",
            "profile_id": profile_id,
            "routes": [],
            "scheduler_reloaded": False,
        }

    new_routing: dict[str, str] = {}
    for umop in desired_umops:
        new_routing[umop] = profile_id
    for pattern, cid in existing_routing.items():
        if cid == profile_id:
            continue
        if pattern not in new_routing:
            new_routing[pattern] = cid

    if new_routing != existing_routing:
        await ucr.update_routing_data(new_routing)

    logger.info(
        "LongTermMemory native group sync done: profile=%s routes=%s icl_max=%d history_max=%d scheduler_reloaded=%s",
        profile_id,
        desired_umops,
        cfg.group_icl_max_messages,
        cfg.group_history_max_messages,
        scheduler_reloaded,
    )
    return {
        "synced": True,
        "profile_id": profile_id,
        "routes": desired_umops,
        "scheduler_reloaded": scheduler_reloaded,
    }


async def extract_native_group_history_lines(
    context: Any,
    *,
    platform_id: str,
    umo: str,
    limit: int = 80,
) -> list[str]:
    """Read recent persisted ordinary group chat lines from AstrBot's native history store."""
    mgr = getattr(context, "message_history_manager", None)
    if mgr is None or not platform_id or not umo:
        return []
    try:
        records = await mgr.get(
            platform_id=platform_id,
            user_id=umo,
            page=1,
            page_size=max(1, limit),
        )
    except Exception as exc:
        logger.debug("LongTermMemory failed reading native group history: %s", exc)
        return []

    lines: list[str] = []
    for rec in records:
        content = getattr(rec, "content", None)
        if not isinstance(content, Mapping):
            continue
        role = str(content.get("type") or "user")
        if role == "bot":
            sender = "机器人"
        else:
            sender = str(
                getattr(rec, "sender_name", "") or getattr(rec, "sender_id", "") or "群友"
            ).strip()
        parts = content.get("message", [])
        if not isinstance(parts, list):
            continue
        text_chunks: list[str] = []
        has_substantive_text = False
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            ptype = str(part.get("type") or "")
            if ptype == "plain":
                t = str(part.get("text") or "").strip()
                if t:
                    if not (t.startswith("[") and t.endswith("]")):
                        has_substantive_text = True
                    text_chunks.append(t)
            elif ptype == "at":
                name = str(part.get("name") or part.get("user_id") or "").strip()
                if name:
                    text_chunks.append(f"@{name}")
            elif ptype == "reply":
                r_sender = str(part.get("sender_name") or "").strip()
                r_text = str(part.get("text") or "").strip()
                if r_text:
                    has_substantive_text = True
                    prefix = f"回复{r_sender}:" if r_sender else "回复:"
                    text_chunks.append(f"[{prefix}{r_text[:80]}]")
        merged = " ".join(text_chunks).strip()
        if not merged or not has_substantive_text:
            continue
        if merged.startswith("/"):
            continue
        lines.append(f"[{sender}]: {merged[:220]}")
    return lines
