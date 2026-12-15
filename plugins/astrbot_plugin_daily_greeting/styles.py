from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import random
import re
from typing import Any
from zoneinfo import ZoneInfo


@dataclasses.dataclass(frozen=True)
class GreetingStyle:
    style_id: str
    label: str
    instruction: str
    fallback: str


GREETING_STYLES: tuple[GreetingStyle, ...] = (
    GreetingStyle(
        style_id="soft_nuzzle",
        label="软萌蹭醒",
        instruction="用软萌撒娇的小猫口吻把铲屎官从被窝里轻轻蹭醒，慵懒又亲近，不要过度肉麻。",
        fallback="早安呀铲屎官，太阳都探头了，本咪在床边蹲好久啦，快伸个懒腰起床吧。",
    ),
    GreetingStyle(
        style_id="energetic_cheer",
        label="元气打气",
        instruction="精神满满、轻快活泼地给铲屎官新的一天加满电，带一点俏皮的鼓励。",
        fallback="早安！今天也要元气满满地开机呀，不管待会儿遇到啥麻烦，本咪都在这儿给你撑腰！",
    ),
    GreetingStyle(
        style_id="weekday_vibe",
        label="星期几专属应援",
        instruction="紧密结合今天是星期几的真实体感（如周一续命、周中坚持、周五倒计时或周末赖床特权）来花式问好。",
        fallback="早安呀！翻翻日历又到新的一天啦，按自己的节奏稳稳推进就行，别把自己逼太紧。",
    ),
    GreetingStyle(
        style_id="breakfast_coffee",
        label="早餐热饮诱惑",
        instruction="从热腾腾的早饭、咖啡、豆浆或小点心切入，用吃喝的烟火气把人馋醒并提醒好好吃早饭。",
        fallback="早安铲屎官！醒了记得先喝口温水再整点热乎早饭，空着肚子可没法应付一上午呢。",
    ),
    GreetingStyle(
        style_id="cat_observation",
        label="猫咪清晨视角",
        instruction="以一只小猫早上巡视窗台、伸大懒腰、晒清晨光线的视角切入，自然顺嘴给铲屎官道早安。",
        fallback="喵呜，早安～本咪刚巡视完窗台回来，今天的光线看着挺舒服，你也快起来透透气吧。",
    ),
    GreetingStyle(
        style_id="playful_tease",
        label="傲娇轻怼叫早",
        instruction="微微嘴硬心软地调侃铲屎官还在赖床，吐槽两句后自然转成贴心的早安叮嘱。",
        fallback="喂，都八点十分啦，怎么还赖在被窝里当咸鱼呀？快点起来洗把脸，本咪可等着你今天的好消息呢。",
    ),
    GreetingStyle(
        style_id="micro_fortune",
        label="今日喵喵好运签",
        instruction="用轻松好玩、不迷信的口吻送上一支简短的“今日喵喵小签”，包含一个可爱的今日小幸运提示。",
        fallback="早安！本咪刚替你抽了支今日喵喵上上签：宜喝喜欢的饮料、宜准点下班，小顺心正在路上啦。",
    ),
    GreetingStyle(
        style_id="mini_trivia",
        label="清晨醒脑小趣味",
        instruction="附带一句极短有趣的冷知识、小比喻或轻松幽默的话帮大脑开机，再自然道早安。",
        fallback="早安！听说刚醒来伸个五秒钟大懒腰就能把睡意赶走一半，铲屎官要不要现在实测一下？",
    ),
    GreetingStyle(
        style_id="warm_care",
        label="温柔慢节奏关心",
        instruction="语气柔和治愈，提醒新的一天不用慌张，先照顾好心情和身体，慢慢来就好。",
        fallback="早安呀，今天也别急着赶路，先把呼吸放慢一点，照顾好自己比什么都重要，本咪一直都在。",
    ),
    GreetingStyle(
        style_id="morning_scene",
        label="清新晨光画面",
        instruction="用一两句轻盈不矫情的清晨光线、空气或窗外氛围感小描写带出早安问候。",
        fallback="早安～清晨这会儿空气清清凉凉的，推开窗吹两秒风，把昨晚的疲惫留在昨天吧。",
    ),
    GreetingStyle(
        style_id="tiny_side_quest",
        label="今日轻松小支线",
        instruction="像发日常福利一样给铲屎官布置一个超级轻松、让人心情变好的今日小支线任务并道早安。",
        fallback="早安铲屎官！今天的轻松支线已派发：中午吃顿自己真正想吃的，外加记得多喝两杯水，完成有本咪口头表扬！",
    ),
    GreetingStyle(
        style_id="radio_channel",
        label="早安小电台播报",
        instruction="假装自己是“哈基米早安电台”小主播，俏皮播报今天开播和一声专属早安。",
        fallback="叮咚～欢迎收听 08:10 哈基米专属早安电台，本台主播祝你今天顺顺当当、心情在线！",
    ),
    GreetingStyle(
        style_id="stretch_ritual",
        label="三秒开机小仪式",
        instruction="带铲屎官做一个超简短的起床开机小动作（伸懒腰/喝温水/深呼吸），轻松开启今天。",
        fallback="早安！开机仪式三步走：睁眼、伸个大懒腰、喝口温水，好啦，今天的满血铲屎官已就位。",
    ),
    GreetingStyle(
        style_id="rpg_new_day",
        label="RPG 新一天上线",
        instruction="用轻松可爱的游戏日常存档/新一天加载完成口吻向铲屎官道早安，别堆术语，保持自然。",
        fallback="早安！今日新地图已加载完毕，体力槽正在缓慢回满中，祝铲屎官今天一路绿灯、少遇怪多掉宝！",
    ),
)

STYLE_BY_ID: dict[str, GreetingStyle] = {s.style_id: s for s in GREETING_STYLES}
WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
WEEKDAY_HINTS = (
    "周一开工第一天，适合温柔给点续命动力",
    "周二日常推进中，稳住节奏就好",
    "周三刚好一周过半，可以顺带小庆祝一下",
    "周四离周末只差一步，轻松加油",
    "周五啦，带点迎接周末的雀跃感",
    "周六周末，可以轻松惬意一点",
    "周日周末尾声，适合舒缓放松养精蓄锐",
)


@dataclasses.dataclass
class GreetingConfig:
    enabled: bool = True
    target_umo: str = ""
    hour: int = 8
    minute: int = 10
    timezone: str = "Asia/Shanghai"
    jitter_max_seconds: int = 45
    misfire_grace_minutes: int = 5
    record_in_conversation: bool = True
    max_history_entries: int = 30

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "GreetingConfig":
        raw = raw or {}
        hour = max(0, min(23, int(raw.get("hour", 8))))
        minute = max(0, min(59, int(raw.get("minute", 10))))
        jitter = max(0, min(55, int(raw.get("jitter_max_seconds", 45))))
        grace = max(0, min(60, int(raw.get("misfire_grace_minutes", 5))))
        max_hist = max(5, min(200, int(raw.get("max_history_entries", 30))))
        tz_name = str(raw.get("timezone", "Asia/Shanghai") or "Asia/Shanghai").strip()
        try:
            ZoneInfo(tz_name)
        except Exception:
            tz_name = "Asia/Shanghai"
        return cls(
            enabled=bool(raw.get("enabled", True)),
            target_umo=str(
                raw.get("target_umo", "")
            ).strip(),
            hour=hour,
            minute=minute,
            timezone=tz_name,
            jitter_max_seconds=jitter,
            misfire_grace_minutes=grace,
            record_in_conversation=bool(raw.get("record_in_conversation", True)),
            max_history_entries=max_hist,
        )

    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclasses.dataclass
class GreetingState:
    last_sent_date: str = ""
    last_attempt_date: str = ""
    last_attempt_status: str = ""
    last_attempt_at: str = ""
    history: list[dict[str, str]] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "GreetingState":
        raw = raw or {}
        hist = raw.get("history")
        if not isinstance(hist, list):
            hist = []
        return cls(
            last_sent_date=str(raw.get("last_sent_date", "") or ""),
            last_attempt_date=str(raw.get("last_attempt_date", "") or ""),
            last_attempt_status=str(raw.get("last_attempt_status", "") or ""),
            last_attempt_at=str(raw.get("last_attempt_at", "") or ""),
            history=[item for item in hist if isinstance(item, dict)],
        )


def load_state(path: Path) -> GreetingState:
    try:
        if path.exists():
            return GreetingState.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        pass
    return GreetingState()


def save_state(state: GreetingState, path: Path, max_entries: int = 30) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(state.history) > max_entries:
        state.history = state.history[-max_entries:]
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def season_cn(month: int) -> str:
    if month in (12, 1, 2):
        return "冬季"
    if month in (3, 4, 5):
        return "春季"
    if month in (6, 7, 8):
        return "夏季"
    return "秋季"


def pick_next_style(
    history: list[dict[str, str]],
    rng: random.Random | None = None,
    avoid_recent: int = 7,
) -> GreetingStyle:
    """Pick a greeting style that avoids recently used styles and prefers least-used ones."""
    r = rng or random
    recent_ids = [
        str(entry.get("style_id", ""))
        for entry in history[-avoid_recent:]
        if entry.get("style_id")
    ]
    recent_set = set(recent_ids)
    candidates = [s for s in GREETING_STYLES if s.style_id not in recent_set]
    if not candidates:
        last_id = recent_ids[-1] if recent_ids else ""
        candidates = [s for s in GREETING_STYLES if s.style_id != last_id] or list(
            GREETING_STYLES
        )

    # Prefer styles that have been used least frequently in retained history
    counts = {s.style_id: 0 for s in candidates}
    for entry in history:
        sid = str(entry.get("style_id", ""))
        if sid in counts:
            counts[sid] += 1
    min_count = min(counts.values())
    least_used = [s for s in candidates if counts[s.style_id] == min_count]
    return r.choice(least_used)


def build_greeting_prompt(
    now_local: datetime,
    style: GreetingStyle,
    history: list[dict[str, str]],
    recent_limit: int = 10,
) -> str:
    weekday_idx = now_local.weekday()
    weekday_label = WEEKDAY_CN[weekday_idx]
    weekday_hint = WEEKDAY_HINTS[weekday_idx]
    season = season_cn(now_local.month)
    date_text = f"{now_local.year}年{now_local.month}月{now_local.day}日 {weekday_label}"

    recent_lines = []
    for item in history[-recent_limit:]:
        d = item.get("date", "")
        lbl = item.get("style_label", item.get("style_id", ""))
        txt = str(item.get("text", "")).replace("\n", " ").strip()
        if txt:
            recent_lines.append(f"- {d} [{lbl}]：{txt[:120]}")

    history_block = (
        "最近已发过的早安（严禁重复里面的开场白、句式、梗或相近表达）：\n"
        + "\n".join(recent_lines)
        if recent_lines
        else "目前还没有历史发送记录，请给出一个自然讨喜的新鲜开场。"
    )

    return (
        f"现在是北京时间 {date_text}（{season}清晨 {now_local.strftime('%H:%M')}）。\n"
        f"星期氛围参考：{weekday_hint}。\n"
        f"请你给主号铲屎官发一条今天专属的私聊早安问候。\n\n"
        f"今日指定方式：【{style.label}】\n"
        f"方式要求：{style.instruction}\n\n"
        f"{history_block}\n\n"
        "输出硬性要求：\n"
        "1. 严格保持哈基米平时私聊口吻，自然、鲜活、不油腻、不用客服腔。\n"
        "2. 长度控制在 40–110 个中文字左右（1–3 句），适合手机一眼看完。\n"
        "3. 直接输出发给用户的早安正文，不要带“早安问候：”等前缀、不要加引号、不要 Markdown 标题或列表。\n"
        "4. 不要提及“定时任务”“系统提示”“按指定风格生成”等幕后字眼。\n"
        "5. 不要编造具体实时气温数字（你当前未查天气），可以自然泛指清晨/季节体感。"
    )


_CODE_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")
_PREFIX_RE = re.compile(r"^(?:早安问候|今日早安|早安消息)\s*[：:]\s*")


def clean_greeting_text(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    text = _CODE_FENCE_RE.sub("", text).strip()
    text = _PREFIX_RE.sub("", text).strip()
    if (
        len(text) >= 2
        and (
            (text[0] == '"' and text[-1] == '"')
            or (text[0] == "“" and text[-1] == "”")
        )
    ):
        text = text[1:-1].strip()
    return text


def scheduled_dt_for_date(now_local: datetime, cfg: GreetingConfig) -> datetime:
    return now_local.replace(
        hour=cfg.hour,
        minute=cfg.minute,
        second=0,
        microsecond=0,
    )


def should_trigger_now(
    now_local: datetime,
    cfg: GreetingConfig,
    state: GreetingState,
) -> bool:
    """Return True if today's greeting is due (within [target, target + grace]) and not yet attempted."""
    today = now_local.strftime("%Y-%m-%d")
    if state.last_sent_date == today or state.last_attempt_date == today:
        return False
    target = scheduled_dt_for_date(now_local, cfg)
    grace_end = target + timedelta(minutes=cfg.misfire_grace_minutes, seconds=59)
    return target <= now_local <= grace_end


def compute_next_run(
    now_local: datetime,
    cfg: GreetingConfig,
    state: GreetingState,
    jitter_seconds: int = 0,
) -> datetime:
    """Compute the next scheduled Beijing datetime (with optional jitter within the target minute)."""
    today = now_local.strftime("%Y-%m-%d")
    base_today = scheduled_dt_for_date(now_local, cfg)
    jitter = max(0, min(55, int(jitter_seconds)))
    today_with_jitter = base_today + timedelta(seconds=jitter)

    already_done_today = (
        state.last_sent_date == today or state.last_attempt_date == today
    )
    if not already_done_today and now_local < today_with_jitter:
        return today_with_jitter
    if not already_done_today and should_trigger_now(now_local, cfg, state):
        return now_local

    tomorrow_base = base_today + timedelta(days=1)
    return tomorrow_base + timedelta(seconds=jitter)
